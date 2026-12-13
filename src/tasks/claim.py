# -*- coding: utf-8 -*-
"""V2-D01-B：学生领取任务的业务逻辑（幂等 + 真实事务 + 审计）。

三条硬性规则，全部有物理保证
--------------------------
1. **身份只来自 TrustedContext**。本模块没有任何函数接受 user_id 参数：
   调用方必须传 ctx，user_id 从 ctx.user_id 取。请求体里的 user_id 在
   HTTP 层就被 FAIL_SCHEMA 拒绝（见 student_task_routes）。
2. **幂等有物理保证**。仅靠"先查再插"在并发下会漏：两个请求同时查不到行，
   然后各自插入。真正的防线是 task_claims 的
   UNIQUE(user_id, task_version_id)。这里照抄 repository.commit_difficulty
   的 except IntegrityError -> rollback -> 回查既有行 模式，返回既有
   training_run_id 且 created=False，绝不产生第二个 TrainingRun。
3. **审计同事务**。claim 与 submit 各写一条 audit_records；业务行与审计行
   要么一起提交，要么一起回滚（对齐 G13 / F05）。

404 / 403 / 409 的判定顺序（顺序本身就是契约）
--------------------------------------------
  a. 任务不存在            -> 404 FAIL_NOT_FOUND
  b. 任务未发布            -> 404 FAIL_NOT_FOUND（不泄露"存在但未发布"）
  c. 不属于本班 scope      -> 403 FAIL_AUTHZ
  d. 已有领取              -> 幂等成功（200, created=False）
  e. 首次领取              -> 201, created=True

为什么"未发布"用 404 而不是 403：未发布任务对学生根本不存在，用 403 会泄露
"这个 id 真实存在"的信息。只有**跨班**才用 403 —— 明确告知"你无权"。
"""
from __future__ import annotations
from src.shared.timeutil import now_iso_utc
from src.shared.ids import new_business_id

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext, TaskStep
from src.contracts.class_ids import canonical
from src.persistence.models import (
    AuditRecordRow, PublishedTaskRow, TaskClaimRow, TrainingProgressEventRow,
    TrainingRunRow,
)

#: 已发布状态。历史行 status 可能为 NULL（迁移前建的行），按 published 处理。
TASK_STATUS_PUBLISHED = "published"

#: 审计动作名（冻结，验收按此字符串断言）。
ACTION_CLAIM = "STUDENT_CLAIM_TASK"
ACTION_PROGRESS = "STUDENT_PROGRESS_EVENT"
ACTION_SUBMIT = "STUDENT_SUBMIT_TASK"

#: 合法的进度事件名（白名单，冻结）。
#:
#: 为什么必须白名单：event 会原样落进 training_progress_events.event。
#: 没有白名单时任何字符串（例如 "hacked_done"）都能写库 —— 这是一个
#: **未校验的用户输入落库**。它当下不污染 percent（percent 只按
#: event='step_done' 过滤），但将来任何按 event 分类的统计/报表都会被
#: 这条脏数据污染，而且脏数据一旦落库就再也无法回溯区分"合法但少见"
#: 和"用户乱传"。
#:
#: 校验放在**服务层**而不是 pydantic 模型里，是为了让错误码是
#: FAIL_SCHEMA(400) 而不是 pydantic 的 422 —— 与项目既有契约口径一致。
VALID_PROGRESS_EVENTS = ("step_done", "step_started", "step_failed", "note")

#: event 缺省值。空字符串/None 视为未指定，按默认事件处理（保留既有语义）。
DEFAULT_PROGRESS_EVENT = "step_done"


# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_iso_utc()


# W1: 12 位十六进制契约不变（保留本地别名）
def _new_id(prefix: str) -> str:
    return new_business_id(prefix)


def is_published(row: PublishedTaskRow) -> bool:
    """任务行是否已发布。

    历史行 status 为 NULL 时按 published 处理：迁移已回填，但测试里手写的
    INSERT 可能不带该列。把它们当成"未发布"会让既有数据凭空消失。
    """
    return (row.status or TASK_STATUS_PUBLISHED) == TASK_STATUS_PUBLISHED


def task_steps(row: PublishedTaskRow) -> List[TaskStep]:
    """解析任务的步骤定义；坏数据返回空列表而不是 500。"""
    try:
        raw = json.loads(row.steps_json or "[]")
    except (TypeError, ValueError):
        return []
    steps: List[TaskStep] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            try:
                steps.append(TaskStep(**item))
            except Exception:
                continue
    return steps


def load_task(session: Session, task_version_id: str) -> PublishedTaskRow:
    """按 task_version_id 取任务行；不存在 -> 404。

    注意：这里**不做**班级过滤，因为"不存在"必须先于"无权"判定，
    否则跨班访问会被误报成 404，破坏 403 语义（与 get_lesson_task 同理）。
    """
    row = session.execute(select(PublishedTaskRow).where(
        PublishedTaskRow.task_version_id == task_version_id)).scalars().first()
    if row is None:
        raise ContractError(FailCode.FAIL_NOT_FOUND, "unknown task_version_id")
    return row


def require_claimable(ctx: TrustedContext, task: PublishedTaskRow) -> None:
    """未发布 -> 404；跨班 -> 403。顺序不可颠倒。"""
    if not is_published(task):
        raise ContractError(FailCode.FAIL_NOT_FOUND,
                            "task_version_id is not published")
    if not ctx.has_class(task.class_id) or (task.tenant_id and task.tenant_id != ctx.tenant_id):
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "task_version belongs to another class")


def find_claim(session: Session, user_id: str,
               task_version_id: str) -> Optional[TaskClaimRow]:
    return session.execute(select(TaskClaimRow).where(
        TaskClaimRow.user_id == user_id,
        TaskClaimRow.task_version_id == task_version_id)).scalars().first()


class ClaimService:
    """领取 / 提交 / 进度事件的唯一写入口。一个实例 = 一个 sessionmaker。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ------------------------------------------------------------------
    # 领取
    # ------------------------------------------------------------------
    def claim(self, ctx: TrustedContext, task_version_id: str, *,
              operation_id: str = "") -> Dict[str, Any]:
        """领取任务。返回 ClaimTaskOutput 等价 dict（含 created 标志）。

        created=True -> HTTP 201；created=False -> HTTP 200（幂等重放）。
        """
        with self.Session() as s:
            task = load_task(s, task_version_id)
            require_claimable(ctx, task)

            existing = find_claim(s, ctx.user_id, task_version_id)
            if existing is not None:
                # 幂等：不新建 TrainingRun、不写第二条审计。
                return self._claim_view(existing, created=False)

            op = operation_id or self._claim_operation_id(ctx.user_id, task_version_id)
            # 复用既有 TrainingRun（如果有）：
            # 种子数据/历史流程可能已经为学生建过 run（例如 TR-SYN-A）。再建一个
            # 会让同一个 (user, task) 出现两个 run，违反"只产生一个 TrainingRun"
            # 的验收口径，也会让权威读路径（repository 按 run 查进度）看到空进度。
            # 因此先找同用户同课次的既有 run，找到就挂靠，找不到才新建。
            existing_run = s.execute(select(TrainingRunRow).where(
                TrainingRunRow.user_id == ctx.user_id,
                TrainingRunRow.task_version_id == task_version_id)).scalars().first()
            run_id = existing_run.training_run_id if existing_run is not None else _new_id("TR-")
            claim_id = _new_id("CLM-")
            now = _now()
            try:
                # 只有找不到既有 run 时才 INSERT；复用既有 run 时绝不能再插一行
                # （training_run_id 是唯一键，重插会直接撞主键）。
                if existing_run is None:
                    s.add(TrainingRunRow(
                        training_run_id=run_id, user_id=ctx.user_id,
                        tenant_id=ctx.tenant_id, class_id=canonical(task.class_id),
                        published_task_id=task.published_task_id,
                        task_version_id=task_version_id, status="active"))
                row = TaskClaimRow(
                    claim_id=claim_id, operation_id=op, user_id=ctx.user_id,
                    tenant_id=ctx.tenant_id, class_id=canonical(task.class_id),
                    task_version_id=task_version_id,
                    published_task_id=task.published_task_id,
                    training_run_id=run_id, status="claimed", claimed_at=now)
                audit = AuditRecordRow(
                    record_id=claim_id, operation_id=op,
                    actor_hash=ctx.user_hash(), action=ACTION_CLAIM,
                    trace_id=ctx.trace_id, created_at=now)
                s.add(row)
                s.add(audit)
                s.commit()
                return self._claim_view(row, created=True)
            except IntegrityError:
                # 并发下另一请求先插入成功：回查既有行，返回幂等结果。
                s.rollback()
                existing = find_claim(s, ctx.user_id, task_version_id)
                if existing is None:
                    raise ContractError(
                        FailCode.FAIL_DB,
                        "claim unique conflict but no existing row found")
                return self._claim_view(existing, created=False)
            except ContractError:
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(
                    FailCode.FAIL_DB,
                    "claim failed and transaction rolled back: " + str(exc))

    @staticmethod
    def _claim_operation_id(user_id: str, task_version_id: str) -> str:
        """缺省幂等键：由 (user, task) 确定性派生，重试得到同一个值。"""
        return "OP-CLAIM-" + uuid.uuid5(
            uuid.NAMESPACE_URL,
            "v2d01:claim:" + user_id + ":" + task_version_id).hex[:16]

    @staticmethod
    def _claim_view(row: TaskClaimRow, *, created: bool) -> Dict[str, Any]:
        return {
            "claim_id": row.claim_id,
            "training_run_id": row.training_run_id,
            "task_version_id": row.task_version_id,
            "published_task_id": row.published_task_id,
            "class_id": row.class_id,
            "status": row.status,
            "claimed_at": row.claimed_at,
            "created": created,
        }

    # ------------------------------------------------------------------
    # 进度事件
    # ------------------------------------------------------------------
    def record_progress(self, ctx: TrustedContext, task_version_id: str, *,
                        step_no: int, event: str = "step_done",
                        note: str = "", operation_id: str = "") -> Dict[str, Any]:
        """记录一条训练过程事件（append-only）。

        已提交的任务再记事件 -> 409 FAIL_VERSION_CONFLICT：
        提交是一个终态，提交后还能继续加进度就等于"提交"没有意义。
        """
        with self.Session() as s:
            task = load_task(s, task_version_id)
            require_claimable(ctx, task)
            claim_row = find_claim(s, ctx.user_id, task_version_id)
            if claim_row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "no claim for this task_version_id; claim first")
            if claim_row.status == "submitted":
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "task already submitted; no further progress events accepted")

            steps = task_steps(task)
            if steps and not any(st.step_no == step_no for st in steps):
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "step_no out of range for this task (1..%d)" % len(steps))

            # 白名单校验（位置刻意放在 404/409/step_no 之后）：
            #   * "已提交 -> 409" 是更具体的状态冲突，必须优先于参数错误，
            #     否则一个已提交的任务传错 event 会报 400，掩盖真实原因；
            #   * 空值按默认事件处理，保持 event or "step_done" 的既有语义。
            event = (event or DEFAULT_PROGRESS_EVENT)
            if event not in VALID_PROGRESS_EVENTS:
                raise ContractError(
                    FailCode.FAIL_SCHEMA,
                    "unknown progress event: " + str(event),
                    detail={"allowed": list(VALID_PROGRESS_EVENTS)})

            op = operation_id or _new_id("OP-PRG-")
            # 幂等：同一 operation_id 重放不重复记一步。
            dup = s.execute(select(TrainingProgressEventRow).where(
                TrainingProgressEventRow.operation_id == op)).scalars().first()
            if dup is not None:
                return self._event_view(dup, created=False)

            now = _now()
            try:
                row = TrainingProgressEventRow(
                    event_id=_new_id("EVT-"), operation_id=op,
                    training_run_id=claim_row.training_run_id,
                    user_id=ctx.user_id, task_version_id=task_version_id,
                    step_no=step_no, event=event,
                    note=note or "", created_at=now)
                audit = AuditRecordRow(
                    record_id=row.event_id, operation_id=op,
                    actor_hash=ctx.user_hash(), action=ACTION_PROGRESS,
                    trace_id=ctx.trace_id, created_at=now)
                s.add(row)
                s.add(audit)
                s.commit()
                return self._event_view(row, created=True)
            except IntegrityError:
                s.rollback()
                dup = s.execute(select(TrainingProgressEventRow).where(
                    TrainingProgressEventRow.operation_id == op)).scalars().first()
                if dup is None:
                    raise ContractError(
                        FailCode.FAIL_DB,
                        "progress event unique conflict but no row found")
                return self._event_view(dup, created=False)
            except ContractError:
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(
                    FailCode.FAIL_DB,
                    "progress event failed and transaction rolled back: " + str(exc))

    @staticmethod
    def _event_view(row: TrainingProgressEventRow, *, created: bool) -> Dict[str, Any]:
        return {
            "event_id": row.event_id,
            "training_run_id": row.training_run_id,
            "task_version_id": row.task_version_id,
            "step_no": row.step_no,
            "event": row.event,
            "note": row.note,
            "created_at": row.created_at,
            "created": created,
        }

    # ------------------------------------------------------------------
    # 提交
    # ------------------------------------------------------------------
    def submit(self, ctx: TrustedContext, task_version_id: str, *,
               operation_id: str = "") -> Dict[str, Any]:
        """claimed -> submitted。重复提交幂等返回，不写第二条审计。"""
        with self.Session() as s:
            task = load_task(s, task_version_id)
            require_claimable(ctx, task)
            claim_row = find_claim(s, ctx.user_id, task_version_id)
            if claim_row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "no claim for this task_version_id; claim first")
            if claim_row.status == "submitted":
                return self._submit_view(claim_row, created=False)

            op = operation_id or self._submit_operation_id(ctx.user_id, task_version_id)
            now = _now()
            try:
                claim_row.status = "submitted"
                claim_row.submitted_at = now
                audit = AuditRecordRow(
                    record_id=claim_row.claim_id, operation_id=op,
                    actor_hash=ctx.user_hash(), action=ACTION_SUBMIT,
                    trace_id=ctx.trace_id, created_at=now)
                s.add(audit)
                s.commit()
                return self._submit_view(claim_row, created=True)
            except IntegrityError:
                s.rollback()
                row = find_claim(s, ctx.user_id, task_version_id)
                if row is None:
                    raise ContractError(FailCode.FAIL_DB,
                                        "submit conflict but no claim row found")
                return self._submit_view(row, created=False)
            except ContractError:
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(
                    FailCode.FAIL_DB,
                    "submit failed and transaction rolled back: " + str(exc))

    @staticmethod
    def _submit_operation_id(user_id: str, task_version_id: str) -> str:
        return "OP-SUBMIT-" + uuid.uuid5(
            uuid.NAMESPACE_URL,
            "v2d01:submit:" + user_id + ":" + task_version_id).hex[:16]

    @staticmethod
    def _submit_view(row: TaskClaimRow, *, created: bool) -> Dict[str, Any]:
        return {
            "claim_id": row.claim_id,
            "training_run_id": row.training_run_id,
            "task_version_id": row.task_version_id,
            "status": row.status,
            "submitted_at": row.submitted_at or "",
            "created": created,
        }
