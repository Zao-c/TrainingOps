# -*- coding: utf-8 -*-
"""教学方案绑定内容的核验、正式版本登记与读回。

写入沿用协调器传入的持锁会话；回执及跨域事务顺序由协调器负责。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence.models import LessonTaskVersionRow, PlanRow, PlanRevisionRow, PublishedTaskRow
from src.shared.ids import new_business_id
from src.shared.timeutil import now_iso_utc
from src.tasks.publish import PublishService


class PlanContent:
    """管理方案绑定的任务版本及其发布归属。"""

    def __init__(self, session_factory: sessionmaker, publish_service: PublishService):
        self.Session = session_factory
        self.publish_service = publish_service

    def assert_bound_content_unchanged(self, session: Session, plan: PlanRow,
                                        rev: PlanRevisionRow) -> None:
        """校验任务内容仍与教师批准的修订一致，沿用调用方的会话。"""
        from src.teaching.plan import task_content_fingerprint

        expected = getattr(rev, "bound_content_hash", "") or ""
        if not expected or not rev.task_version_id or expected.startswith("ltv:"):
            return

        task = session.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == rev.task_version_id
        )).scalars().first()
        draft_prefix = "TV-DRAFT-"
        if task is None and rev.task_version_id.startswith(draft_prefix):
            # 发布会替换草稿版本号，任务 ID 保持稳定。
            task_id = rev.task_version_id[len(draft_prefix):]
            task = session.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == task_id
            )).scalars().first()
        if task is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "bound task no longer exists: " + str(rev.task_version_id))

        # 正式发布只改变版本与状态；仍需核对批准时的正文指纹。
        current = task_content_fingerprint(task)
        if current != expected:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "bound task content changed after approval; re-approval is required",
                detail={"reason_code": "bound_content_changed",
                        "plan_id": plan.plan_id,
                        "revision_no": int(rev.revision_no or 0),
                        "task_version_id": rev.task_version_id,
                        "approved_fingerprint": expected,
                        "current_fingerprint": current})

    def publish_task_version(self, s: Session, ctx: TrustedContext, plan: PlanRow,
                             rev: PlanRevisionRow, op: str) -> str:
        """在调用方持锁事务中发布任务或复用既有正式版本。"""
        from sqlalchemy import select as _select
        # TA-36：教师明确绑定的正式版本按输入复用。
        bound_formal = bool(rev.task_version_id) and not str(
            rev.task_version_id).startswith("TV-DRAFT-")
        if bound_formal:
            reuse = s.execute(_select(LessonTaskVersionRow).where(
                LessonTaskVersionRow.task_version_id == rev.task_version_id,
                LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().first()
            if reuse is not None:
                from src.contracts.class_ids import canonical as _canon
                if _canon(str(reuse.class_id)) == _canon(str(plan.class_id)):
                    return str(reuse.task_version_id)

        already_rows = s.execute(_select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.task_version_id == rev.task_version_id,
            LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().all()
        own_key = str(op) + "-PUB"
        for row in already_rows:
            if (row.operation_id or "") == own_key:
                return str(row.task_version_id)
            if not (row.operation_id or ""):
                from src.persistence.models import PublishOperationRow as _POR
                _probe_task = s.execute(_select(PublishedTaskRow).where(
                    PublishedTaskRow.task_version_id == rev.task_version_id)
                ).scalars().first()
                if _probe_task is None and str(
                        rev.task_version_id).startswith("TV-DRAFT-"):
                    _probe_task = s.execute(_select(PublishedTaskRow).where(
                        PublishedTaskRow.task_id == str(
                            rev.task_version_id)[len("TV-DRAFT-"):])).scalars().first()
                _task_id = (_probe_task.task_id if _probe_task is not None else "")
                bookkeeping = s.execute(_select(_POR).where(
                    _POR.task_id == _task_id)).scalars().all() if _task_id else []
                if bookkeeping:
                    raise ContractError(
                        FailCode.FAIL_BUSINESS_VALIDATION,
                        "this task was published by another operation; the "
                        "interrupted publish must not claim it",
                        detail={"reason_code": "version_owned_by_other_operation",
                                "task_version_id": row.task_version_id,
                                "task_id": _task_id,
                                "registered_operations": [
                                    b.operation_id for b in bookkeeping][:5],
                                "operation_id": op})
                return str(row.task_version_id)
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "this task version was published by another operation; "
                "the interrupted publish must not claim it",
                detail={"reason_code": "version_owned_by_other_operation",
                        "task_version_id": row.task_version_id,
                        "own_operation_id": row.operation_id or "",
                        "expected_operation_id": own_key,
                        "operation_id": op})

        task = s.execute(_select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == rev.task_version_id)).scalars().first()
        if task is None and str(rev.task_version_id).startswith("TV-DRAFT-"):
            task = s.execute(_select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == str(rev.task_version_id)[len("TV-DRAFT-"):])
            ).scalars().first()
        if task is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "bound task no longer exists: "
                                + str(rev.task_version_id))
        if (task.status or "") == "published":
            pre = s.execute(_select(LessonTaskVersionRow).where(
                LessonTaskVersionRow.lesson_id == plan.lesson_id,
                LessonTaskVersionRow.source_task_id == task.task_id,
                LessonTaskVersionRow.status.in_(("published", "superseded")))).scalars().all()
            for row in pre:
                if (row.operation_id or "") == own_key:
                    return str(row.task_version_id)
                if not (row.operation_id or ""):
                    continue
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "this lesson revision was created by another publish operation; "
                    "the interrupted publish must not claim it",
                    detail={"reason_code": "version_owned_by_other_operation",
                            "task_version_id": row.task_version_id,
                            "own_operation_id": row.operation_id or "",
                            "expected_operation_id": own_key,
                            "operation_id": op})
            return str(self._register_lesson_revision(s, ctx, plan, task, rev, op))
        out = self.publish_service.publish_task(
            ctx, str(task.task_id), operation_id=op + "-PUB",
            lesson_id=plan.lesson_id, session=s)
        return str(out.get("task_version_id") or "")

    def _register_lesson_revision(self, s, ctx: TrustedContext, plan: PlanRow,
                                  task, rev: PlanRevisionRow,
                                  op: str = "") -> str:
        """把一条**已发布**任务登记为本课次的下一修订 —— 在当前持锁事务内。"""
        from sqlalchemy import func as _func
        from src.persistence.models import AuditRecordRow
        now = now_iso_utc()
        if task is None or not getattr(task, "task_version_id", ""):
            raise ContractError(FailCode.FAIL_DB,
                                "published task has no task_version_id")
        if (task.status or "") != "published":
            raise ContractError(
                FailCode.FAIL_VERSION_CONFLICT,
                "only a published task can become a lesson revision",
                detail={"task_id": task.task_id, "status": task.status or ""})
        existing = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.task_version_id == task.task_version_id,
            LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().first()
        if existing is not None:
            return str(existing.task_version_id)
        max_no = s.execute(select(_func.max(LessonTaskVersionRow.revision_no)).where(
            LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalar()
        revision_no = int(max_no or 0) + 1
        s.execute(
            LessonTaskVersionRow.__table__.update().where(
                LessonTaskVersionRow.lesson_id == plan.lesson_id,
                LessonTaskVersionRow.status == "published",
            ).values(status="superseded"))
        row = LessonTaskVersionRow(
            revision_id=new_business_id("LTV-"), lesson_id=plan.lesson_id,
            class_id=plan.class_id, revision_no=revision_no,
            task_version_id=task.task_version_id,
            published_task_id=task.published_task_id or "",
            source_task_id=task.task_id, status="published",
            operation_id=(str(op) + "-PUB") if op else None,
            published_by=ctx.user_id, published_at=now, created_at=now)
        s.add(row)
        s.add(AuditRecordRow(
            record_id=row.revision_id, operation_id=new_business_id("OP-PLAN-PUB-"),
            actor_hash=ctx.user_hash(), action="TEACHER_PUBLISH_LESSON_REVISION",
            trace_id=ctx.trace_id, created_at=now))
        s.flush()
        return str(row.task_version_id)

    def find_published_by_task(self, plan: PlanRow, rev: PlanRevisionRow,
                                op: str = "") -> str:
        """按**稳定任务身份 + 发布操作身份**找回本次发布产生的正式版本。

        草稿发布后，修订里保存的 `TV-DRAFT-...` 已被替换成正式 `TV-...`，
        因此不能用它做唯一线索。稳定身份是任务行本身：
        修订绑定草稿 -> 取 task_id；绑定正式版本 -> 反查 task_id；
        然后在该课次的正式修订里找"来源任务就是这个 task_id"的那一条。

        TA-35（P1）：**必须再核对发布操作身份**。
        验收复现：教师从正常任务发布入口用**另一个操作键**把同一草稿发到同一
        课次，随后恢复本次中断的方案，对账就把别人的发布记成自己的成果，审计
        把两次动作归为一次。判据是修订行的 `operation_id` 必须等于本次回执
        自己的发布子键（`op + "-PUB"`）。没有该事实时返回空串，让调用方保留
        "未完成"状态，而不是认领一条不属于它的版本。
        """
        from src.persistence.models import LessonTaskVersionRow as _LTV
        from src.persistence.models import PublishedTaskRow as _PT
        if not rev.task_version_id:
            return ""
        with self.Session() as s:
            task = s.execute(select(_PT).where(
                _PT.task_version_id == rev.task_version_id)).scalars().first()
            if task is None and str(rev.task_version_id).startswith("TV-DRAFT-"):
                task = s.execute(select(_PT).where(
                    _PT.task_id == str(rev.task_version_id)[len("TV-DRAFT-"):])).scalars().first()
            if task is None:
                return ""
            # ---- TA-38（P1）：必须包含被取代的历史版本 ----
            # 验收复现：第一次发布已提交、回执只记了步骤；教师正常发布下一版后，
            # 旧版状态变为 superseded。此时对账只查 status='published' 永远找不到
            # 那一条，于是回执卡在 partial。旧版本的"历史事实"不会因为被取代而消失，
            # 它只是不再是当前生效版本。
            #
            # 归属仍由操作键证明（见下），因此放宽状态不会认领别人的成果。
            rows = s.execute(select(_LTV).where(
                _LTV.lesson_id == plan.lesson_id,
                _LTV.source_task_id == task.task_id,
                _LTV.status.in_(("published", "superseded")))).scalars().all()
        if not rows:
            return ""
        if op:
            # 1) 本次发布自己写的：精确对上子键。
            own = [r for r in rows if (r.operation_id or "") == str(op) + "-PUB"]
            if own:
                return str(own[0].task_version_id)
            # 2) 历史登记：修订行没有操作键，且**没有任何发布登记**指向该任务。
            #    有登记就说明这次版本来自某个具体发布动作，不属于本次 -> 不认领。
            from src.persistence.models import PublishOperationRow as _POR
            registered = False
            with self.Session() as s2:
                registered = bool(s2.execute(select(_POR).where(
                    _POR.task_id == task.task_id)).scalars().all())
            if not registered:
                legacy = [r for r in rows if not (r.operation_id or "")]
                if legacy:
                    return str(legacy[0].task_version_id)
            return ""
        return str(rows[0].task_version_id)

    def read_published_back(self, plan: PlanRow, rev: PlanRevisionRow,
                             expected: str = "", op: str = "") -> str:
        """核心域读回：这一条修订对应的内容是否已登记为该课次的正式版本。"""
        if not rev.task_version_id and not expected:
            return ""
        if rev.task_version_id and not str(rev.task_version_id).startswith("TV-DRAFT-"):
            with self.Session() as s:
                reuse = s.execute(select(LessonTaskVersionRow).where(
                    LessonTaskVersionRow.task_version_id == rev.task_version_id,
                    LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().first()
            if reuse is not None:
                return str(reuse.task_version_id)
        with self.Session() as s:
            for wanted in (expected, rev.task_version_id):
                if not wanted:
                    continue
                rows = s.execute(select(LessonTaskVersionRow).where(
                    LessonTaskVersionRow.lesson_id == plan.lesson_id,
                    LessonTaskVersionRow.task_version_id == wanted)).scalars().all()
                for row in rows:
                    row_op = row.operation_id or ""
                    if op and row_op:
                        if row_op != str(op) + "-PUB":
                            continue
                        return row.task_version_id
                    if op and not row_op:
                        continue
                    return row.task_version_id
            return ""

