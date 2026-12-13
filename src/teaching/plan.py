# -*- coding: utf-8 -*-
"""WP03-A（TA-28）：持久化方案修订 + 教师决定。

业务问题
--------
WP01 解决了「内容版本」：课次 v1/v2 各自独立可回读。WP02 解决了「资源能否占用」。
但教师真正要批的是**两者的一次组合**：这一次课用什么任务内容、占哪几块资源、
冲突时改成什么。这个组合在库里此前没有身份，于是出现三个具体缺口：

  1. 旧决定能审批新修订。审批只记 plan/时间，Agent 在教师看过之后又追加一版，
     回执就会被算到新修订上；
  2. 预审、拒绝、取消与批准共用一个写入口，事后分不清「看过」「拒过」「批过」；
  3. 没有地方记录「这一版依据了哪些冲突/维修事实」，教师无法复核判断依据。

本模块补**决定层**，不重复内容层与资源层：

    plans              一次课的一次安排方案（稳定身份）
    plan_revisions     只追加的修订；内容冻结在 holds_json / evidence_json
    teacher_decisions  每行**绑定一条具体修订**（revision_id 非冗余）

为什么决定必须绑定修订
----------------------
教师点开页面到点下批准之间，Agent 可能已经追加 v3。若决定按「方案当前版本」
落库，批准的就会是教师从未看过的内容。因此请求必须显式给出 revision_no，
服务端只认那一版；旧审批**绝不会**被解释成对新修订的批准。

状态机（冻结字符串，验收按此断言）
--------------------------------
    revision:  defined --approve--> approved --(新修订)--> superseded
                     --reject---> rejected
                     --cancel---> cancelled

    decision:  preview / approve / reject / cancel

只有 approve 可能写 committed=1（且要业务侧真正写入成功）。preview / reject /
cancel **恒不产生**正式预约或公开任务 —— 这不是约定，是下面代码里的分支结构：
非 approve 的决定根本不会调用任何业务写入。

幂等与并发
----------
* 追加修订用 UNIQUE(plan_id, revision_no) 兜底：先查 max 再插在并发下会出两个
  v2，撞唯一约束后回查既有行返回同一修订（与 lesson_task_versions 同构）。
* 决定用**条件 UPDATE** 抢占：`WHERE status='defined'` 的 rowcount 决定谁是
  唯一赢家。这与 TA-27 修好的 booking 审批同口径——只靠读后判断在 SQLite 与
  PostgreSQL 上都会双写。

身份与授权
----------
身份只来自 TrustedContext；作用域只来自 ctx.class_scope_ids，跨班是 403 不是 404。
"""
from __future__ import annotations

import json
from hashlib import sha256
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import (
    ContractError, CreatePlanInput, FailCode, PlanDecisionInput, PlanRevisionInput,
    PlanDecisionView, PlanRevisionView, PlanView, TrustedContext,
)
from src.contracts.class_ids import canonical
from src.shared.ids import new_business_id
from src.shared.timeutil import now_iso_utc
from src.persistence.models import (
    AuditRecordRow, LessonRow, PlanRevisionRow, PlanRow, TeacherDecisionRow,
)

# ---- 冻结状态字符串 ----
PLAN_DRAFT = "draft"
PLAN_APPROVED = "approved"
PLAN_REJECTED = "rejected"
PLAN_CANCELLED = "cancelled"
PLAN_PUBLISHED = "published"

REVISION_DEFINED = "defined"
REVISION_APPROVED = "approved"
REVISION_REJECTED = "rejected"
REVISION_CANCELLED = "cancelled"
REVISION_SUPERSEDED = "superseded"

DECISION_PREVIEW = "preview"
DECISION_APPROVE = "approve"
DECISION_REJECT = "reject"
DECISION_CANCEL = "cancel"

DECISIONS = (DECISION_PREVIEW, DECISION_APPROVE, DECISION_REJECT, DECISION_CANCEL)

DECISION_RECORDED = "recorded"
DECISION_COMMITTED = "committed"
#: 撤销态：方案被取消或修订被取代后，原批准决定不再生效（TA-30）。
DECISION_REVOKED = "revoked"

#: 审计动作名（冻结，验收按此断言）。
ACTION_CREATE_PLAN = "TEACHER_CREATE_PLAN"
ACTION_APPEND_REVISION = "TEACHER_APPEND_PLAN_REVISION"
ACTION_PREVIEW = "TEACHER_PREVIEW_PLAN_REVISION"
ACTION_APPROVE = "TEACHER_APPROVE_PLAN_REVISION"
ACTION_REJECT = "TEACHER_REJECT_PLAN_REVISION"
ACTION_CANCEL = "TEACHER_CANCEL_PLAN_REVISION"

ACTION_BY_DECISION = {
    DECISION_PREVIEW: ACTION_PREVIEW,
    DECISION_APPROVE: ACTION_APPROVE,
    DECISION_REJECT: ACTION_REJECT,
    DECISION_CANCEL: ACTION_CANCEL,
}


def _now() -> str:
    return now_iso_utc()


def _new_id(prefix: str) -> str:
    return new_business_id(prefix)


def _require_teacher_scope(ctx: TrustedContext, class_id: str) -> str:
    """教师 + 班级作用域校验；顺序与 publish.py / lesson.py 一致。"""
    if not ctx.is_teacher():
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "only a teacher/admin may manage plans")
    if not ctx.has_class(class_id):
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "class_id is not in the teacher's class_scope_ids")
    return canonical(str(class_id))


def normalize_holds(raw: List[Any]) -> List[Dict[str, Any]]:
    """把资源占用规范化成可比较、可哈希的稳定形状。

    为什么规范化发生在**写入点**：TA-22 的实测教训是首次写入存了
    `2026-11-9T08:00`、重试却拿原始输入比对，于是完全相同的请求被判成改约。
    这里同理：`8:00` 与 `08:00` 必须是同一个占用，日期 `2026-1-9` 与
    `2026-01-09` 也必须是同一天。

    **任何无法规范化的输入都直接拒绝**，绝不"尽力猜测"后写入一个近似值——
    接近但错误的区间会成为一条看不见的占用。
    """
    from src.business.resource_tree import hhmm_to_min, normalize_date, validate_interval

    out: List[Dict[str, Any]] = []
    for item in raw or []:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if not isinstance(item, dict):
            raise ContractError(FailCode.FAIL_SCHEMA, "resource hold must be an object")
        resource_id = str(item.get("resource_id") or "").strip()
        if not resource_id:
            raise ContractError(FailCode.FAIL_SCHEMA, "resource_id is required")
        day = normalize_date(str(item.get("date") or ""))
        start_min = hhmm_to_min(str(item.get("start") or ""))
        end_min = hhmm_to_min(str(item.get("end") or ""))
        validate_interval(start_min, end_min)
        norm = {
            "resource_id": resource_id,
            "date": day,
            "start": "%02d:%02d" % (start_min // 60, start_min % 60),
            "end": "%02d:%02d" % (end_min // 60, end_min % 60),
        }
        if norm in out:
            # 完全相同的占用写两遍没有语义差别，去重而不是报错：调用方（Agent）
            # 可能把同一块资源既写在主安排里又写在备选里。
            continue
        out.append(norm)
    out.sort(key=lambda h: (h["date"], h["start"], h["end"], h["resource_id"]))
    return out


def task_content_fingerprint(task) -> str:
    """任务行内容的稳定指纹：标题 + 目标 + 步骤 + 要求 + 材料。

    用途：草稿是可修改的，而教师批准的是**当时看到的内容**。把指纹随修订落库，
    发布前重算比对，就能发现「批准后草稿被改过」，从而要求重新审批。
    不含 status / 时间戳：那些不改变「学生将看到什么」。
    """
    payload = json.dumps({
        "title": task.title or "",
        "goal": task.goal or "",
        "steps": task.steps_json or "[]",
        "requirements": task.requirements or "",
        "material_refs": task.material_refs_json or "[]",
        "deadline": task.deadline or "",
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "t:" + sha256(payload.encode("utf-8")).hexdigest()[:32]


def content_hash(lesson_id: str, task_version_id: str, holds: List[Dict[str, Any]],
                 evidence: List[str], bound_content_hash: str = "") -> str:
    """修订内容的稳定指纹：同一内容两次追加得到同一哈希。

    用途不是去重（修订号仍是权威身份），而是让「教师批的这一版」在事后可被
    独立核对：把哈希与修订内容一起写进审计行，内容被改动就能被发现。
    """
    payload = json.dumps({
        "lesson_id": lesson_id,
        "task_version_id": task_version_id,
        "holds": holds,
        "evidence": list(evidence or []),
        "bound": bound_content_hash or "",
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()[:32]


class PlanService:
    """方案与教师决定的唯一写入口。一个实例 = 一个 sessionmaker（core 库）。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------
    def get_plan(self, ctx: TrustedContext, plan_id: str) -> Dict[str, Any]:
        """方案视图（含全部修订号与最新决定）。不存在 404，跨班 403。"""
        with self.Session() as s:
            plan = self._load_plan(s, plan_id)
            _require_teacher_scope(ctx, plan.class_id)
            return self._plan_view(s, plan)

    def list_revisions(self, ctx: TrustedContext, plan_id: str) -> List[Dict[str, Any]]:
        """某方案的全部修订（升序）。每条的批准状态独立可读。"""
        with self.Session() as s:
            plan = self._load_plan(s, plan_id)
            _require_teacher_scope(ctx, plan.class_id)
            rows = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.plan_id == plan.plan_id)).scalars().all()
            rows = sorted(rows, key=lambda r: int(r.revision_no or 0))
            return [self._revision_view(r) for r in rows]

    def list_decisions(self, ctx: TrustedContext, plan_id: str) -> List[Dict[str, Any]]:
        """某方案的全部决定（升序）。每行都带着它绑定的修订号。"""
        with self.Session() as s:
            plan = self._load_plan(s, plan_id)
            _require_teacher_scope(ctx, plan.class_id)
            rows = s.execute(select(TeacherDecisionRow).where(
                TeacherDecisionRow.plan_id == plan.plan_id)).scalars().all()
            rows = sorted(rows, key=lambda r: (int(r.revision_no or 0), r.id or 0))
            return [self._decision_view(r) for r in rows]

    # ------------------------------------------------------------------
    # 写：方案
    # ------------------------------------------------------------------
    def create_plan(self, ctx: TrustedContext, payload: CreatePlanInput) -> Dict[str, Any]:
        """为某个课次开一份方案。方案本身不含内容，内容在修订里。"""
        with self.Session() as s:
            lesson = s.execute(select(LessonRow).where(
                LessonRow.lesson_id == payload.lesson_id)).scalars().first()
            if lesson is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown lesson_id: " + str(payload.lesson_id))
            class_id = _require_teacher_scope(ctx, lesson.class_id)
            now = _now()
            plan = PlanRow(
                plan_id=_new_id("PLN-"), lesson_id=lesson.lesson_id,
                class_id=class_id, title=payload.title or "",
                status=PLAN_DRAFT, current_revision_no=0, approved_revision_no=0,
                created_by=ctx.user_id, created_at=now)
            try:
                s.add(plan)
                s.add(self._audit(ctx, plan.plan_id, ACTION_CREATE_PLAN, now))
                s.commit()
            except ContractError:
                s.rollback()
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(FailCode.FAIL_DB,
                                    "create_plan failed and rolled back: " + str(exc))
            return self._plan_view(s, plan)

    def append_revision(self, ctx: TrustedContext, plan_id: str,
                        payload: PlanRevisionInput) -> Dict[str, Any]:
        """向方案追加一条修订（只追加，不改写已有修订）。

        前置条件顺序固定：
          1. 方案存在（404 先于 403）；
          2. 教师 + 班级作用域（403）；
          3. 修订里的课次必须与方案一致（跨课次 -> 409，不是悄悄改写）；
          4. task_version_id 若给出，必须是本课次已发布的修订（草稿不能成为正式安排）。

        副作用：插入一条修订 + 审计一行；**不**产生任何公开任务或预约。
        """
        now = _now()
        holds = normalize_holds(list(payload.resource_holds or []))
        evidence = [str(x) for x in (payload.evidence_refs or [])]
        with self.Session() as s:
            plan = self._load_plan(s, plan_id)
            class_id = _require_teacher_scope(ctx, plan.class_id)

            if payload.lesson_id and payload.lesson_id != plan.lesson_id:
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "revision lesson_id does not match the plan's lesson",
                    detail={"plan_lesson_id": plan.lesson_id,
                            "revision_lesson_id": payload.lesson_id})

            bound_fingerprint = ""
            if payload.task_version_id:
                bound_fingerprint = self._assert_task_version_belongs(
                    s, plan, payload.task_version_id)

            # 已进入业务写入的方案不再接受裸追加：那会让"业务侧已发布的内容"
            # 与"方案当前修订"悄悄分叉。要改已发布的安排必须先显式重开方案
            # （WP03-B 的补偿入口），否则批准回执与业务事实会对不上。
            if (plan.status or "") == PLAN_PUBLISHED:
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "plan is already published; reopen it before adding a revision",
                    detail={"reason_code": "plan_published_readonly",
                            "plan_id": plan.plan_id, "status": plan.status})

            max_no = s.execute(select(func.max(PlanRevisionRow.revision_no)).where(
                PlanRevisionRow.plan_id == plan.plan_id)).scalar()
            revision_no = int(max_no or 0) + 1
            row = PlanRevisionRow(
                revision_id=_new_id("PRV-"), plan_id=plan.plan_id,
                lesson_id=plan.lesson_id, class_id=class_id,
                revision_no=revision_no,
                task_version_id=payload.task_version_id or "",
                summary=payload.summary or "",
                holds_json=json.dumps(holds, ensure_ascii=False),
                evidence_json=json.dumps(evidence, ensure_ascii=False),
                status=REVISION_DEFINED,
                content_hash=content_hash(plan.lesson_id, payload.task_version_id or "",
                                          holds, evidence, bound_fingerprint),
                bound_content_hash=bound_fingerprint,
                created_by=ctx.user_id, created_at=now)
            try:
                # 新修订取代该方案下**全部**已批准修订（不是"当时那一条"）。
                # TA-30 修复：此前只作废当时 status=approved 的行，而如果存在两条
                # 同时 approved（由逐条批准造成），追加只能干掉其中一条，剩下那条
                # 仍然"生效"。这里按 plan_id 全量作废，不留残余。
                s.execute(
                    update(PlanRevisionRow).where(
                        PlanRevisionRow.plan_id == plan.plan_id,
                        PlanRevisionRow.status == REVISION_APPROVED,
                    ).values(status=REVISION_SUPERSEDED))
                s.add(row)
                # 追加修订必须把方案从「已批准」退回「待批准」：
                # 否则会出现「方案状态 approved，但被批准的那一版已被 superseded」
                # 的自相矛盾状态，回执说方案已批准，实际却没有生效的批准版。
                # approved_revision_no 归零表示「当前没有生效的批准」，历史批准
                # 事实仍完整保存在 teacher_decisions 里（不删不改）。
                values = {"current_revision_no": revision_no}
                if (plan.status or "") in (PLAN_APPROVED, PLAN_REJECTED):
                    values["status"] = PLAN_DRAFT
                    values["approved_revision_no"] = 0
                s.execute(update(PlanRow).where(
                    PlanRow.plan_id == plan.plan_id).values(**values))
                s.add(self._audit(ctx, row.revision_id, ACTION_APPEND_REVISION, now,
                                  content_hash=row.content_hash))
                s.commit()
            except IntegrityError as exc:
                s.rollback()
                # 并发追加：另一请求先拿到了这个 revision_no。回查后返回既有行，
                # 让调用方拿到确定的「第几版」，而不是一个 500。
                existing = s.execute(select(PlanRevisionRow).where(
                    PlanRevisionRow.plan_id == plan.plan_id,
                    PlanRevisionRow.revision_no == revision_no)).scalars().first()
                if existing is not None:
                    return self._revision_view(existing)
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "concurrent revision append detected; plan revision already advanced",
                    detail={"plan_id": plan.plan_id, "reason": str(exc)})
            except ContractError:
                s.rollback()
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(FailCode.FAIL_DB,
                                    "append_revision failed and rolled back: " + str(exc))
            return self._revision_view(row)

    # ------------------------------------------------------------------
    # 写：教师决定（唯一可能产生正式动作的入口）
    # ------------------------------------------------------------------
    def decide(self, ctx: TrustedContext, plan_id: str,
               payload: PlanDecisionInput) -> Dict[str, Any]:
        """教师对**指定修订**下决定。

        这是本轮的核心不变量：

          * preview / reject / cancel：只写决定行 + 审计，**不调用任何业务写入**，
            committed 恒为 0，方案不进入 published；
          * approve：先以条件 UPDATE 抢占该修订的决定权（唯一赢家），再写决定行，
            业务侧落库由跨域协调层负责（见 WP03-B）。本层此刻仍**不**直接创建
            预约或公开任务，因此即便业务侧尚未接入，也不会出现「批了但没落」。

        旧决定不能发布新修订：请求带着 revision_no，服务端只在这一条修订上操作；
        追加新修订会把 approved 改成 superseded，此后对**旧修订**再决定会被拒。
        """
        decision = str(payload.decision or "").strip().lower()
        if decision not in DECISIONS:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "decision must be one of " + ", ".join(DECISIONS))
        now = _now()
        with self.Session() as s:
            plan = self._load_plan(s, plan_id)
            _require_teacher_scope(ctx, plan.class_id)
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.plan_id == plan.plan_id,
                PlanRevisionRow.revision_no == int(payload.revision_no))).scalars().first()
            if rev is None:
                raise ContractError(
                    FailCode.FAIL_NOT_FOUND,
                    "unknown revision_no for this plan: " + str(payload.revision_no),
                    detail={"plan_id": plan.plan_id,
                            "revision_no": int(payload.revision_no),
                            "known_revision_nos": self._revision_nos(s, plan.plan_id)})

            # 旧决定不能作用于已被取代的修订：那是"批一个已经不生效的版本"，
            # 会让回执与方案当前状态对不上。明确拒绝而不是静默成功。
            if rev.status in (REVISION_SUPERSEDED, REVISION_CANCELLED, REVISION_REJECTED) \
                    and decision in (DECISION_APPROVE, DECISION_PREVIEW):
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "revision is " + str(rev.status) + " and cannot be " + decision + "ed",
                    detail={"reason_code": "revision_not_decidable",
                            "plan_id": plan.plan_id,
                            "revision_no": int(rev.revision_no),
                            "current_status": rev.status})

            target_status = {
                DECISION_PREVIEW: REVISION_DEFINED,
                DECISION_APPROVE: REVISION_APPROVED,
                DECISION_REJECT: REVISION_REJECTED,
                DECISION_CANCEL: REVISION_CANCELLED,
            }[decision]

            # ---- 条件 UPDATE：谁是唯一赢家由 rowcount 决定 ----
            # 预审不改变修订生命周期，因此不参与抢占；它永远是可重复的只读动作。
            if decision != DECISION_PREVIEW:
                if decision == DECISION_APPROVE:
                    allowed_from = [REVISION_DEFINED]
                elif decision == DECISION_REJECT:
                    # 拒绝只作用于尚未被批准的修订：批准过的东西要收回，
                    # 语义是「取消」而不是「拒绝」。
                    allowed_from = [REVISION_DEFINED]
                else:  # DECISION_CANCEL
                    # 取消是「这件事不做了」的终态，因此从 defined / approved /
                    # rejected 都能进入；已取消的再取消仍然拒绝（幂等由调用方
                    # 读回执，而不是重复落一条决定）。
                    allowed_from = [REVISION_DEFINED, REVISION_APPROVED,
                                    REVISION_REJECTED]
                won = s.execute(
                    update(PlanRevisionRow).where(
                        PlanRevisionRow.plan_id == plan.plan_id,
                        PlanRevisionRow.revision_no == int(rev.revision_no),
                        PlanRevisionRow.status.in_(allowed_from),
                    ).values(status=target_status)).rowcount
                if not won:
                    s.refresh(rev)
                    raise ContractError(
                        FailCode.FAIL_BUSINESS_VALIDATION,
                        "revision is already " + str(rev.status)
                        + ", cannot " + decision + " it",
                        detail={"reason_code": "revision_not_decidable",
                                "plan_id": plan.plan_id,
                                "revision_no": int(rev.revision_no),
                                "current_status": rev.status})
                if decision == DECISION_APPROVE:
                    # TA-30（P1）：批准必须让**方案内只有一条**生效修订。
                    # 此前只把目标行改成 approved，于是先批 v1 再批 v2，两条都
                    # 保持 approved；发布与对账又各自只检查"这一行是不是
                    # approved"，于是旧的 v1 也能被发布。
                    # 现在：先把同方案其它 approved 行统一作废，再写方案级
                    # approved_revision_no —— 后者是唯一的"生效目标"。
                    s.execute(
                        update(PlanRevisionRow).where(
                            PlanRevisionRow.plan_id == plan.plan_id,
                            PlanRevisionRow.revision_no != int(rev.revision_no),
                            PlanRevisionRow.status == REVISION_APPROVED,
                        ).values(status=REVISION_SUPERSEDED))
                    s.execute(update(PlanRow).where(
                        PlanRow.plan_id == plan.plan_id).values(
                        status=PLAN_APPROVED,
                        approved_revision_no=int(rev.revision_no)))
                elif decision == DECISION_REJECT:
                    s.execute(update(PlanRow).where(
                        PlanRow.plan_id == plan.plan_id).values(status=PLAN_REJECTED))
                elif decision == DECISION_CANCEL:
                    # TA-30（P1）：取消必须同时撤销方案级的生效批准。
                    # 只改 status 会让 approved_revision_no 仍指着一条已被取消的
                    # 修订，对账据此继续补写并报 committed（验收复现的阻断）。
                    s.execute(update(PlanRow).where(
                        PlanRow.plan_id == plan.plan_id).values(
                        status=PLAN_CANCELLED,
                        approved_revision_no=0))
                    s.execute(
                        update(TeacherDecisionRow).where(
                            TeacherDecisionRow.plan_id == plan.plan_id,
                            TeacherDecisionRow.decision == DECISION_APPROVE,
                            TeacherDecisionRow.status != DECISION_REVOKED,
                        ).values(status=DECISION_REVOKED))

            committed = 0
            # 关键：只有 approve 才可能把 committed 置 1。业务侧真正写入成功后
            # 由跨域协调层回填（WP03-B）；本层此时没有创建预约/公开任务。
            committed_task_version_id = ""
            row = TeacherDecisionRow(
                decision_id=_new_id("DEC-"), plan_id=plan.plan_id,
                revision_no=int(rev.revision_no),
                revision_id=rev.revision_id,
                decision=decision,
                status=DECISION_RECORDED,
                note=payload.note or "",
                committed=committed,
                committed_task_version_id=committed_task_version_id,
                decided_by=ctx.user_id, decided_at=now)
            try:
                s.add(row)
                s.add(self._audit(ctx, row.decision_id,
                                  ACTION_BY_DECISION[decision], now))
                s.commit()
            except ContractError:
                s.rollback()
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(FailCode.FAIL_DB,
                                    "decision failed and rolled back: " + str(exc))
            return self._decision_view(row)

    # ------------------------------------------------------------------
    # 生效目标：发布 / 重试 / 对账共用的唯一判定
    # ------------------------------------------------------------------
    @staticmethod
    def effective_approval(s: Session, plan: PlanRow, rev: PlanRevisionRow,
                           decision_id: str = "") -> TeacherDecisionRow:
        """判定「这一条修订此刻是否仍然生效地被批准」，返回那条批准决定。

        为什么必须由一个函数回答（TA-30 的核心修复）：
          * 发布入口曾只检查 `rev.status == approved`；
          * 对账入口完全没有重验；
          * 回填 `committed` 又只信调用方给的 decision_id。
        三处各判各的，于是"取消后仍能发布"、"预审记录被标成已提交"都能发生。

        判定包含四条，全部满足才算生效：
          1. 方案级 approved_revision_no 就是这一条修订（唯一的生效目标）；
          2. 修订行自身仍是 approved；
          3. 存在一条 approve 决定指向它，且该决定未被撤销；
          4. 若调用方显式给了 decision_id，它必须**正是**那条批准决定。
        失败一律抛 FAIL_BUSINESS_VALIDATION + reason_code，让调用方拿到可操作原因。
        """
        reason = ""
        detail: Dict[str, Any] = {"plan_id": plan.plan_id,
                                  "revision_no": int(rev.revision_no or 0)}
        # 顺序刻意从「最具体的原因」排到「最笼统」：调用方需要知道**为什么**不能发，
        # 而不是一句笼统的"不生效"。修订自己都没被批准时，先答 revision_not_approved。
        if (plan.status or "") in (PLAN_CANCELLED,):
            reason = "plan_cancelled"
        elif (rev.status or "") != REVISION_APPROVED:
            reason = "revision_not_approved"
            detail["current_status"] = rev.status or ""
        elif int(getattr(plan, "approved_revision_no", 0) or 0) != int(rev.revision_no or 0):
            reason = "revision_not_effective"
            detail["effective_revision_no"] = int(getattr(plan, "approved_revision_no", 0) or 0)

        decision = None
        if not reason:
            decision = s.execute(select(TeacherDecisionRow).where(
                TeacherDecisionRow.plan_id == plan.plan_id,
                TeacherDecisionRow.revision_id == rev.revision_id,
                TeacherDecisionRow.decision == DECISION_APPROVE,
                TeacherDecisionRow.status != DECISION_REVOKED,
            ).order_by(TeacherDecisionRow.id.desc())).scalars().first()
            if decision is None:
                reason = "approval_missing"
            elif decision_id and decision.decision_id != decision_id:
                # 调用方拿了一份"别的决定"来发布：可能是预审记录，也可能是另一份
                # 方案的决定。两者都必须拒绝，且不产生任何写入。
                reason = "decision_mismatch"
                detail["expected_decision_id"] = decision.decision_id
                detail["given_decision_id"] = decision_id

        if reason:
            detail["reason_code"] = reason
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "revision is not effectively approved: " + reason,
                detail=detail)
        return decision
    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    @staticmethod
    def _load_plan(s: Session, plan_id: str) -> PlanRow:
        row = s.execute(select(PlanRow).where(
            PlanRow.plan_id == plan_id)).scalars().first()
        if row is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "unknown plan_id: " + str(plan_id))
        return row

    @staticmethod
    def _revision_nos(s: Session, plan_id: str) -> List[int]:
        rows = s.execute(select(PlanRevisionRow.revision_no).where(
            PlanRevisionRow.plan_id == plan_id)).scalars().all()
        return sorted(int(x or 0) for x in rows)

    @staticmethod
    def _assert_task_version_belongs(s: Session, plan: PlanRow,
                                     task_version_id: str) -> str:
        """修订引用的任务版本必须属于同一班级；返回该内容的稳定指纹。

        TA-30（P1）修复：此前的规则是「只有已发布的任务才能进方案」，于是
        「先审阅草稿、批准后由方案发布」这条主场景根本走不通——用教师入口新建
        的草稿一律 409。

        新规则分两种情况，但**引用同一内容**这一点不变：
          * 已登记课次修订：沿用原校验（版本号唯一确定内容）；
          * 已发布或仍是草稿：要求属于本班，并返回**内容指纹**——
            草稿可变，批准后若内容被改，指纹不符即要求重新审批。

        仍然不允许跨班：批准会把内容发到本课次，跨班引用等于发布别人的内容。
        """
        from src.persistence.models import LessonTaskVersionRow, PublishedTaskRow

        ltv = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.task_version_id == task_version_id)).scalars().first()
        if ltv is not None:
            if ltv.lesson_id != plan.lesson_id:
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "task version belongs to a different lesson",
                    detail={"task_version_id": task_version_id,
                            "task_lesson_id": ltv.lesson_id,
                            "plan_lesson_id": plan.lesson_id})
            return "ltv:" + str(ltv.revision_id)

        task = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == task_version_id)).scalars().first()
        if task is None:
            raise ContractError(
                FailCode.FAIL_NOT_FOUND,
                "unknown task_version_id: " + str(task_version_id))
        if canonical(str(task.class_id)) != canonical(plan.class_id):
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "task version belongs to another class")
        return task_content_fingerprint(task)

    @staticmethod
    def _audit(ctx: TrustedContext, record_id: str, action: str, now: str,
               content_hash: str = "") -> AuditRecordRow:
        """审计行。

        audit_records 没有自由扩展列，因此修订内容哈希只放在追加修订的
        operation_id 里（形如 OP-PLAN-<hash>），其余决定沿用普通操作号。
        需要一个独立字段时应该加列并写迁移，而不是把语义塞进不相关的列。
        """
        op = ("OP-PLAN-" + content_hash) if content_hash else _new_id("OP-PLAN-")
        return AuditRecordRow(
            record_id=record_id, operation_id=op,
            actor_hash=ctx.user_hash(), action=action,
            trace_id=ctx.trace_id, created_at=now)

    def _plan_view(self, s: Session, plan: PlanRow) -> Dict[str, Any]:
        revs = s.execute(select(PlanRevisionRow).where(
            PlanRevisionRow.plan_id == plan.plan_id)).scalars().all()
        revs = sorted(revs, key=lambda r: int(r.revision_no or 0))
        decs = s.execute(select(TeacherDecisionRow).where(
            TeacherDecisionRow.plan_id == plan.plan_id)).scalars().all()
        decs = sorted(decs, key=lambda r: r.id or 0)
        latest = decs[-1].decision if decs else ""
        approved = [r for r in revs if r.status == REVISION_APPROVED]
        return PlanView(
            plan_id=plan.plan_id, lesson_id=plan.lesson_id,
            class_id=canonical(plan.class_id),
            status=plan.status or PLAN_DRAFT,
            current_revision_no=int(plan.current_revision_no or 0),
            approved_revision_no=int(plan.approved_revision_no or 0),
            latest_decision=latest,
            published=(plan.status or "") == PLAN_PUBLISHED,
            published_task_version_id=(approved[0].task_version_id if approved else ""),
            revision_nos=[int(r.revision_no or 0) for r in revs],
            created_at=plan.created_at or "",
        ).model_dump()

    @staticmethod
    def _revision_view(row: PlanRevisionRow) -> Dict[str, Any]:
        try:
            holds = json.loads(row.holds_json or "[]")
        except (TypeError, ValueError):
            holds = []
        try:
            evidence = json.loads(row.evidence_json or "[]")
        except (TypeError, ValueError):
            evidence = []
        return PlanRevisionView(
            plan_id=row.plan_id, lesson_id=row.lesson_id,
            class_id=canonical(row.class_id),
            revision_no=int(row.revision_no or 0),
            revision_id=row.revision_id,
            task_version_id=row.task_version_id or "",
            summary=row.summary or "",
            status=row.status or REVISION_DEFINED,
            resource_holds=holds if isinstance(holds, list) else [],
            evidence_refs=[str(x) for x in evidence] if isinstance(evidence, list) else [],
            created_at=row.created_at or "",
            approved_decision_id="",
        ).model_dump()

    @staticmethod
    def _decision_view(row: TeacherDecisionRow) -> Dict[str, Any]:
        from src.shared.hashing import user_hash
        return PlanDecisionView(
            decision_id=row.decision_id, plan_id=row.plan_id,
            revision_no=int(row.revision_no or 0),
            revision_id=row.revision_id,
            decision=row.decision, status=row.status or DECISION_RECORDED,
            note=row.note or "", decided_at=row.decided_at or "",
            decided_by_hash=user_hash(row.decided_by) if row.decided_by else "",
            committed=bool(int(row.committed or 0)),
            committed_task_version_id=row.committed_task_version_id or "",
        ).model_dump()
