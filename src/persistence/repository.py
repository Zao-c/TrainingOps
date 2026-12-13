"""Transactional business writes + authoritative reads.

F04 idempotency, F05 rollback, F06 read-after-lost-response are exercised by
real tests in tests/unit/test_persistence.py and tests/unit/test_tools.py.
"""
from __future__ import annotations
from src.shared.ids import new_business_id
from src.shared.timeutil import now_iso_utc
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.contracts.class_ids import expand
from src.contracts import (
    ContractError, FailCode, DifficultyStatus, TrustedContext,
    GetLessonTaskOutput, TaskStep, GetTrainingProgressOutput, DifficultyView,
    SearchLessonMaterialsOutput, EvidenceRef, Proposal,
)
from .models import (
    TrainingRunRow, DifficultyRecordRow, AuditRecordRow,
    PublishedTaskRow, MaterialRefRow, EnrollmentRow,
)


# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_iso_utc()


@dataclass
class RepositoryResult:
    record_id: str
    operation_id: str
    status: str
    created: bool
    trace_id: str


def _current_lesson_revision_row(session, visible_rows):
    """在 `visible_rows` 里找出「本班课次当前生效修订」对应的那一行。

    为什么需要它：课次修订表记录"某课次现在生效的是哪一版"，而学生读侧此前只看
    published_tasks 的 version 最大值。两套规则并存时，课次发了 v2 但 v1 的 version
    更大（历史遗留数据）会让学生看到 v1 —— 这正是 WP01 验收想排除的情况。

    返回 None 表示"本班没有任何生效课次修订"，调用方必须退回原有逻辑。这条
    兼容路径是刻意的：历史任务（无课次）与所有既有 D5 用例都依赖它。

    只做查询、不做权限判定 —— 权限已在调用方第二段完成，这里的 candidates 本身
    就是"有权访问的行"。
    """
    from .models import LessonTaskVersionRow

    if not visible_rows:
        return None
    task_versions = {r.task_version_id for r in visible_rows if r.task_version_id}
    if not task_versions:
        return None
    rev = session.execute(
        select(LessonTaskVersionRow)
        .where(LessonTaskVersionRow.task_version_id.in_(task_versions),
               LessonTaskVersionRow.status == "published")
        .order_by(LessonTaskVersionRow.id.desc())).scalars().first()
    if rev is None:
        return None
    for row in visible_rows:
        if row.task_version_id == rev.task_version_id:
            return row
    return None


class TrainingRepository:
    """All reads/writes go through a sessionmaker; ctx is server-side identity."""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ---------- authoritative reference reads ----------
    def get_lesson_task(self, ctx: TrustedContext, published_task_id: Optional[str] = None) -> GetLessonTaskOutput:
        """返回当前身份有权访问的课次任务：先判存在，再判权限，最后在 scope 内取值。

        为什么必须是两段式（缺陷 D5，Round 21-H 独立复现）
        ---------------------------------------------------
        旧实现是「全局 order_by(version desc) -> first() -> 再判 class」，
        于是**排序**与**授权**互相污染：
          * 别的班存在更高 version 的行时，first() 先取到那一行，
            本班学生反而被判 FAIL_AUTHZ —— 自己的任务被别的班「打断」；
          * 本班行 version 更小时又永远取不到。
        实测不存在任何 version 取值能让两个班同时通过默认路径。
        所以必须先把「排序取值」限制在**本班作用域内**。

        为什么不能「直接给查询加 class 过滤」
        ------------------------------------
        q.where(PublishedTaskRow.class_id.in_(ctx.class_scope_ids)) 会把
        「行存在但无权访问」变成「查不到行」，于是跨班访问从 403(FAIL_AUTHZ)
        退化成 404(FAIL_NOT_FOUND)，破坏 F02 / F10 / P01-F11 承诺的语义：
          * 跨班访问别人的任务 -> 403，明确告知「你无权」，不是「不存在」；
          * 只有真的不存在 / 未发布才 404。
        Round 21-H 中「直接加过滤」的建议已被实测证伪，不要重蹈覆辙。
        """
        with self.Session() as s:
            q = select(PublishedTaskRow)
            if published_task_id:
                q = q.where(PublishedTaskRow.published_task_id == published_task_id)
            rows = s.execute(q).scalars().all()

            # ---- 第零段：草稿隔离（V2-D01）----
            # 教师创建任务后可能先落一行 status='draft' 再发布。本方法服务的是
            # 「学生看到的已发布课次」，草稿/归档**绝不能**从这里泄漏出去，
            # 否则教师还没发布，学生就已经能看到任务内容。
            #
            # 为什么放在存在性判断之前：
            #   草稿对任何非教师都等于「不存在」，若先判权限再过滤，跨班草稿会
            #   返回 403 而暴露「这里有一个你无权访问的任务」。先过滤 -> 404，
            #   与「未发布即不可见」的承诺一致。
            #
            # 为什么 status 为 None 也算已发布：
            #   迁移前写入的历史行没有该列值（迁移已回填 'published'，但测试
            #   夹具直接构造 ORM 对象时该字段为 None）。把 None 当作草稿会让
            #   既有 D5 契约测试全部 404 —— 那是把「缺省」误判成「未发布」。
            #   语义上：一行能出现在本表里，历史上唯一的原因就是它已被发布。
            rows = [r for r in rows
                    if (getattr(r, "status", None) or "published") == "published"]

            # ---- 第一段：存在性（404 与 403 的分界线）----
            # 不存在 / 未发布 -> 404。这一判断**先**于权限判断，
            # 否则「不存在的 id」会被误报成 403，同样破坏契约。
            if not rows:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "no published task for this published_task_id")

            # ---- 第二段：权限（403，绝不退化成 404）----
            # 用 ctx.has_class() 而不是裸的元组成员判断：class_ids.canonical()
            # 让历史别名（C1-SYN / CLASS-SYN-BUS-1）也能正确判定同一个班，
            # 且**不扩大**权限 —— 未知编号原样比较，跨班依旧 False。
            visible = [r for r in rows if ctx.has_class(r.class_id)]
            if not visible:
                raise ContractError(FailCode.FAIL_AUTHZ, "task class not in class_scope_ids")

            # ---- 第三段：在**有权访问的行内**取当前生效的任务 ----
            # 排序范围被限制在 scope 内，因此别的班的高版本行不会再打断本班。
            #
            # WP01-A 收口（TA-09）：优先采用**课次当前修订**。
            # 背景：课次修订表（lesson_task_versions）记录了"某课次现在生效的是
            # 哪一版"，但学生读侧一直只看 published_tasks 的 version 最大值 ——
            # 于是"课次"这一层建了却没被学生端用上，WP01 的验收条件
            # "学生只可读取本班已发布版本"只对了一半。
            #
            # 兼容策略（必须是渐进式，不能一刀切）：
            #   1. 若本班**有**生效课次修订，且该修订对应的任务行在 visible 内，
            #      取它 —— 这是"课次视角"的正确结果；
            #   2. 否则退回原有的"取 version 最大"，历史行（无课次）继续可读，
            #      D5 三段式的既有承诺逐字节不变。
            #
            # 为什么不直接改 SQL：第零/一/二段的顺序是 D5 契约的一部分
            # （跨班必须 403 而不是 404），重写查询会重新引入那个缺陷。
            row = _current_lesson_revision_row(s, visible) or max(
                visible, key=lambda r: (r.version or 0, r.id or 0))

            steps = [TaskStep(**x) for x in json.loads(row.steps_json)]
            return GetLessonTaskOutput(
                task_version_id=row.task_version_id, goal=row.goal, steps=steps,
                material_refs=json.loads(row.material_refs_json))

    def get_training_progress(self, ctx: TrustedContext, training_run_id: str) -> GetTrainingProgressOutput:
        with self.Session() as s:
            run = s.execute(select(TrainingRunRow).where(
                TrainingRunRow.training_run_id == training_run_id)).scalars().first()
            if run is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "training_run not found")
            owner_ok = run.user_id == ctx.user_id
            teacher_ok = ctx.is_teacher() and run.class_id in ctx.class_scope_ids
            if not (owner_ok or teacher_ok):
                raise ContractError(FailCode.FAIL_AUTHZ, "not owner and not an authorised teacher")
            diffs = s.execute(select(DifficultyRecordRow).where(
                DifficultyRecordRow.training_run_id == training_run_id)).scalars().all()
            views = [DifficultyView(record_id=d.record_id, summary=d.summary,
                                    status=DifficultyStatus(d.status),
                                    operation_id=d.operation_id) for d in diffs]

            # ---- V2-D01：真实进度（替换旧的硬编码「合成进度：已完成第 1 步」）----
            # 旧实现把进度写死成一句常量，于是无论学生做了多少步、是否提交，
            # 读到的永远是「已完成第 1 步」——这不是进度，是装饰。现在改为由
            # 真实行推导：
            #   完成步数 = 该 run 下 event='step_done' 的 DISTINCT step_no 数量
            #   总步数   = 该任务版本 steps_json 的长度
            #   提交状态 = task_claims.status（claimed / submitted）
            # 派生值**不落库**：一旦把百分比存下来，它就会和事实漂移，这正是
            # 旧实现腐化的机制。
            from .models import TaskClaimRow, TrainingProgressEventRow
            events = s.execute(select(TrainingProgressEventRow).where(
                TrainingProgressEventRow.training_run_id == training_run_id)).scalars().all()
            done_steps = sorted({int(e.step_no) for e in events
                                 if str(e.event) == "step_done"})
            claim = s.execute(select(TaskClaimRow).where(
                TaskClaimRow.training_run_id == training_run_id)).scalars().first()
            total_steps = 0
            try:
                task_row = s.execute(select(PublishedTaskRow).where(
                    PublishedTaskRow.task_version_id == run.task_version_id)).scalars().first()
                if task_row is not None:
                    total_steps = len(json.loads(task_row.steps_json or "[]"))
            except (TypeError, ValueError):
                total_steps = 0
            claim_status = str(claim.status) if claim is not None else "not_claimed"
            done_n = len(done_steps)
            if total_steps > 0:
                text = "已完成 %d/%d 步" % (done_n, total_steps)
            else:
                text = "已完成 %d 步" % done_n
            if claim_status == "submitted":
                text += "（已提交训练结果）"
            elif claim_status == "claimed":
                text += "（进行中）"
            return GetTrainingProgressOutput(
                training_run_id=training_run_id,
                self_reported_progress=text,
                verified_achievements=[],  # F09: teacher_verified comes from a later, separate path
                unresolved_difficulties=views)

    def current_task_version(self, ctx: TrustedContext) -> str:
        """本班当前正式任务版本（未领取时用的"当前课次"）。

        与 `get_lesson_task` 的选择规则**同源**，但不做草稿/授权判定 ——
        本方法只回答"本班此刻的当前版本是哪个"，供 `/api/materials` 之类
        需要版本号但不宜抛 404 的入口使用（未领取的学生也应能读到资料）。

        返回空串表示"本班没有可用的当前版本"，调用方自行回退。
        """
        try:
            with self.Session() as s:
                # 延迟导入：src.tasks.reader 会 import 本模块，模块级导入成环。
                from src.tasks.reader import expand_scope_ids
                ids = expand_scope_ids(ctx)
                if not ids:
                    return ""
                rows = s.execute(select(PublishedTaskRow).where(
                    PublishedTaskRow.class_id.in_(ids))).scalars().all()
                visible = [r for r in rows
                           if (getattr(r, "status", None) or "published") == "published"]
                if not visible:
                    return ""
                # 与 get_lesson_task 第三段一致：课次当前修订优先，否则取 version 最大。
                row = _current_lesson_revision_row(s, visible) or max(
                    visible, key=lambda r: (r.version or 0, r.id or 0))
                return str(row.task_version_id or "")
        except Exception:
            return ""


    def search_lesson_materials(self, ctx: TrustedContext, task_version_id: str,
                                query: str, top_k: int) -> SearchLessonMaterialsOutput:
        with self.Session() as s:
            task = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == task_version_id)).scalars().first()
            if task is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "unknown task_version_id")
            if task.class_id not in ctx.class_scope_ids:
                raise ContractError(FailCode.FAIL_AUTHZ, "task_version belongs to another class")
            # Query is matched against the summary only; authorised refs of THIS version only.
            rows = s.execute(select(MaterialRefRow).where(
                MaterialRefRow.task_version_id == task_version_id,
                MaterialRefRow.authorized == 1)).scalars().all()

            # ---- 授权必须**实时**判定，不能只看发布时的快照 ----
            # TA-11 实测：撤销本班对某课程的授权后，已发布版本仍返回材料 ——
            # `authorized=1` 是发布那一刻的结论，撤销之后它就是过期数据。
            # 学生仍能看到本班已无权访问的材料，这是权限失效，不是缓存问题。
            #
            # 因此在读取时再判一次，用的是与发布、与 RAG 检索同一套谓词
            # （resolve_material_scope + admits_doc）。三条规则：
            #   1. 有 doc_id 的，按该文档重新判定（单文档授权或课程授权）；
            #   2. 没有 doc_id 的（合成引用），只有课程授权仍在时才下发；
            #   3. 判定不出（空授权）一律不下发 —— fail closed。
            #
            # 注意：这里**不修改**数据库里的 authorized 值。它是"发布时是否通过
            # 校验"的历史事实，应当保留；实时权限是另一件事，用读取时判定表达。
            # 延迟导入：authz.scope 会 import persistence.models，模块级导入
            # 会形成环。这里只在需要判定时载入，代价可忽略（模块已缓存）。
            from src.authz.scope import resolve_material_scope
            scope = resolve_material_scope(s, ctx)
            live = []
            for r in rows:
                doc_id = (getattr(r, "doc_id", "") or "").strip()
                if doc_id:
                    if scope.admits_doc(doc_id, getattr(task, "course_code", "") or ""):
                        live.append(r)
                    continue
                # 合成引用：没有 doc_id，只能靠课程级授权判断。
                course = getattr(task, "course_code", "") or ""
                if course and course in (getattr(scope, "course_codes", ()) or ()):
                    live.append(r)
            rows = live
            scored: List[Tuple[int, MaterialRefRow]] = []
            for r in rows:
                score = sum(1 for tok in set(query) if tok in r.summary) if query else 1
                scored.append((score, r))
            scored.sort(key=lambda x: -x[0])
            picked = [EvidenceRef(evidence_id=r.evidence_id, file_version=r.file_version,
                                  locator=r.locator, summary=r.summary)
                      for _, r in scored[:top_k]]
            return SearchLessonMaterialsOutput(task_version_id=task_version_id, evidences=picked)

    def find_by_operation_id(self, operation_id: str) -> Optional[RepositoryResult]:
        """F06: query the authoritative table after a lost response."""
        with self.Session() as s:
            d = s.execute(select(DifficultyRecordRow).where(
                DifficultyRecordRow.operation_id == operation_id)).scalars().first()
            if d is None:
                return None
            a = s.execute(select(AuditRecordRow).where(
                AuditRecordRow.operation_id == operation_id)).scalars().first()
            return RepositoryResult(record_id=d.record_id, operation_id=d.operation_id,
                                    status=d.status, created=False,
                                    trace_id=a.trace_id if a else "")

    def count_difficulties(self, training_run_id: Optional[str] = None) -> int:
        with self.Session() as s:
            q = select(func.count(DifficultyRecordRow.id))
            if training_run_id:
                q = q.where(DifficultyRecordRow.training_run_id == training_run_id)
            return int(s.execute(q).scalar_one())

    def count_audits(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(AuditRecordRow.id))).scalar_one())

    def list_difficulties_for_teacher(self, ctx: TrustedContext, class_id: str):
        """Minimal teacher view (E2E-S6). Server-side class scope enforced."""
        if not ctx.is_teacher() or not ctx.has_class(class_id):
            raise ContractError(FailCode.FAIL_AUTHZ, "teacher has no scope for class_id")
        # Round-10 / A3：同一个班的历史写法都要命中（旧行可能写成业务域编号）。
        ids = expand(class_id)
        with self.Session() as s:
            runs = s.execute(select(TrainingRunRow.training_run_id).where(
                TrainingRunRow.tenant_id == ctx.tenant_id,
                TrainingRunRow.class_id.in_(ids))).scalars().all()
            out = []
            for rid in runs:
                for d in s.execute(select(DifficultyRecordRow).where(
                        DifficultyRecordRow.training_run_id == rid)).scalars().all():
                    row = {"record_id": d.record_id, "training_run_id": rid,
                           "summary": d.summary, "status": d.status,
                           "operation_id": d.operation_id}
                    if d.escalation_context is not None:
                        row["escalation_context"] = d.escalation_context
                    out.append(row)
            return out

    # ---------- the ONLY business write ----------
    def commit_difficulty(self, *, ctx: TrustedContext, proposal: Proposal,
                          trace_id: str, fault: Optional[str] = None) -> RepositoryResult:
        """Single DB transaction: DifficultyRecord + AuditRecord, or neither.

        fault injection (LOCAL SUBSTITUTE for F05/F06, never used in prod):
          "before_commit" -> raise inside transaction  -> both rows roll back (F05)
          "after_commit"  -> commit then raise         -> row exists, response lost (F06)
        """
        with self.Session() as s:
            try:
                existing = s.execute(select(DifficultyRecordRow).where(
                    DifficultyRecordRow.operation_id == proposal.operation_id)).scalars().first()
                if existing is not None:
                    # F04/F06: idempotent return, no second INSERT.
                    a = s.execute(select(AuditRecordRow).where(
                        AuditRecordRow.operation_id == proposal.operation_id)).scalars().first()
                    return RepositoryResult(existing.record_id, existing.operation_id,
                                            existing.status, False, a.trace_id if a else trace_id)
                record_id = new_business_id("DR-")
                d = DifficultyRecordRow(
                    record_id=record_id, training_run_id=proposal.training_run_id,
                    operation_id=proposal.operation_id, summary=proposal.normalized_summary,
                    evidence_refs_json=json.dumps(proposal.evidence_refs, ensure_ascii=False),
                    escalation_context=proposal.escalation_context,
                    status=DifficultyStatus.STUDENT_REPORTED.value,  # F09 guard
                    proposal_version=proposal.proposal_version, created_at=_now())
                a = AuditRecordRow(
                    record_id=record_id, operation_id=proposal.operation_id,
                    actor_hash=ctx.user_hash(), action="STUDENT_REPORTED_DIFFICULTY",
                    trace_id=trace_id, created_at=_now())
                s.add(d)
                s.add(a)
                if fault == "before_commit":
                    raise RuntimeError("injected DB fault before commit (F05)")
                s.commit()
                if fault == "after_commit":
                    raise RuntimeError("injected response loss after commit (F06)")
                return RepositoryResult(record_id, proposal.operation_id,
                                        DifficultyStatus.STUDENT_REPORTED.value, True, trace_id)
            except IntegrityError:
                s.rollback()
                existing = s.execute(select(DifficultyRecordRow).where(
                    DifficultyRecordRow.operation_id == proposal.operation_id)).scalars().first()
                if existing is None:
                    raise ContractError(FailCode.FAIL_DB, "unique conflict but no row found")
                return RepositoryResult(existing.record_id, existing.operation_id,
                                        existing.status, False, trace_id)
            except ContractError:
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(FailCode.FAIL_DB, "commit failed and transaction rolled back: " + str(exc))
