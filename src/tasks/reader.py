# -*- coding: utf-8 -*-
"""V2-D01-B：学生视角的只读查询（任务列表 + 真实进度）。

与 claim.py 的分工
------------------
* claim.py  : 写（领取 / 进度事件 / 提交），全部事务 + 审计
* reader.py : 读（列表 / 进度），只 SELECT，绝不写

进度计算不在这里实现：它调用 `tasks.progress.compute_progress_summary`，
与 `src/persistence/repository.get_training_progress` 共用同一份逻辑，
因此"权威读路径"和"新接口"不可能给出两个不同的百分比。
"""
from __future__ import annotations

from typing import Any, Dict, List

from sqlalchemy import func, or_, select
from sqlalchemy.orm import sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical, expand
from src.auth.models import UserRow
from src.persistence.models import (
    DifficultyRecordRow, PublishedTaskRow, TaskClaimRow, TaskReviewRow,
    TrainingProgressEventRow,
)
from src.tasks.claim import find_claim, is_published, load_task, require_claimable, task_steps
from src.tasks.progress import STEP_DONE_EVENT, compute_progress_summary
from src.tasks.review import (
    BACKLOG_CLAIM_STATUS, BACKLOG_STATUS_ALL, BACKLOG_STATUS_PENDING,
    BACKLOG_STATUS_REVIEWED, backlog_limit, backlog_offset, backlog_status,
    is_pending_claim, reviewed_claim_ids,
)
from src.shared.hashing import user_hash


class StudentTaskReader:
    """学生端只读查询。作用域永远来自 ctx，绝不来自参数。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ------------------------------------------------------------------
    # GET /api/student/tasks
    # ------------------------------------------------------------------
    def list_tasks(self, ctx: TrustedContext) -> List[Dict[str, Any]]:
        """本班已发布任务列表。

        三条过滤，缺一不可：
          1. class 在本班 scope 内（读侧用 expand() 兼容历史别名写法）；
          2. status == 'published'（草稿/归档对学生不可见）；
          3. 历史 NULL status 行按 published 处理（迁移已回填，但测试手写行可能没有）。

        为什么在 Python 里过滤 status 而不是写进 SQL WHERE：
        `status IS NULL` 也要算作已发布，SQL 里要写 OR 分支；而这里数据量是
        "一个班的已发布任务"，在内存里过滤更直白且不可能漏掉 NULL 分支。
        """
        ids = expand_scope_ids(ctx)
        if not ids:
            return []
        with self.Session() as s:
            rows = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.class_id.in_(ids),
                or_(PublishedTaskRow.tenant_id == ctx.tenant_id, PublishedTaskRow.tenant_id.is_(None),
                    PublishedTaskRow.tenant_id == ""))).scalars().all()
            claims = {row.task_version_id: row.status for row in s.scalars(select(TaskClaimRow).where(
                TaskClaimRow.tenant_id == ctx.tenant_id, TaskClaimRow.user_id == ctx.user_id,
                TaskClaimRow.class_id.in_(ids)))}
            visible = [r for r in rows if is_published(r)]
            visible.sort(key=lambda r: (r.published_at or "", r.id or 0), reverse=True)
            return [dict(self._task_view(row), claim_status=claims.get(row.task_version_id, "not_started"))
                    for row in visible]

    @staticmethod
    def _task_view(row: PublishedTaskRow) -> Dict[str, Any]:
        steps = task_steps(row)
        return {
            "task_id": row.task_id or "",
            "task_version_id": row.task_version_id,
            "published_task_id": row.published_task_id,
            "class_id": row.class_id, "class_key": canonical(row.class_id),
            "title": row.title or row.goal or "",
            "goal": row.goal,
            "course_code": row.course_code or "",
            "requirements": row.requirements or "",
            "deadline": row.deadline or "",
            "status": row.status or "published",
            "version": int(row.version or 1),
            "steps": [st.model_dump() for st in steps],
            "created_at": row.created_at or "",
            "published_at": row.published_at or "",
        }

    # ------------------------------------------------------------------
    # GET /api/student/tasks/{tv}/progress
    # ------------------------------------------------------------------
    def get_progress(self, ctx: TrustedContext, task_version_id: str) -> Dict[str, Any]:
        """真实进度：全部由真实行计算，没有任何硬编码数字或结论。"""
        with self.Session() as s:
            task = load_task(s, task_version_id)
            require_claimable(ctx, task)
            claim_row = find_claim(s, ctx.user_id, task_version_id)
            if claim_row is None or claim_row.tenant_id != ctx.tenant_id:
                raise ContractError(
                    FailCode.FAIL_NOT_FOUND,
                    "no claim for this task_version_id; claim the task first")

            steps = task_steps(task)
            total_steps = len(steps)
            events = s.execute(select(TrainingProgressEventRow).where(
                TrainingProgressEventRow.training_run_id == claim_row.training_run_id
            ).order_by(TrainingProgressEventRow.id)).scalars().all()

            done_nos = [e.step_no for e in events if e.event == STEP_DONE_EVENT]
            diff_count = int(s.execute(select(func.count(DifficultyRecordRow.id)).where(
                DifficultyRecordRow.training_run_id == claim_row.training_run_id)
            ).scalar_one())

            return compute_progress_summary(
                task_version_id=task_version_id,
                training_run_id=claim_row.training_run_id,
                claim_status=claim_row.status,
                total_steps=total_steps,
                completed_step_nos=done_nos,
                difficulty_count=diff_count,
                events=[{"step_no": e.step_no, "event": e.event, "note": e.note,
                         "created_at": e.created_at} for e in events])


class TeacherSubmissionReader:
    """教师端**只读**的提交详情与待审队列（TO-05 / PRD-01 + PRD-02）。

    两条硬性纪律
    ------------
    1. 作用域只来自 ctx。class 过滤永远由 ctx.has_class() 判定，请求参数只能
       收窄、不能扩大；跨班一律 403，绝不退化成 404 或空列表。
    2. **绝不读 learning_reading**。学生的私人阅读笔记（classroom notes）存在
       该表的 notes 列里；本模块只查 task_claims / published_tasks /
       training_progress_events / task_review_records 四张表，因此"笔记不泄露"
       是**结构保证**而不是过滤出来的结果 —— 没有任何一条 SQL 能读到它。

    为什么按 claim 锁定的 task_version_id 回读任务
    --------------------------------------------
    task_claims.task_version_id 是学生领取那一刻的版本快照。教师后来发布同名
    任务的第 2 版，只会在 published_tasks 里新增一行；旧 claim 仍指向第 1 版。
    因此详情必须 join 在 claim.task_version_id 上，改版后回读才能看到"学生当初
    领的那一版"，而不是"现在最新的一版"。
    """

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ------------------------------------------------------------------
    # GET /api/teacher/submissions/{claim_id}
    # ------------------------------------------------------------------
    def submission_detail(self, ctx: TrustedContext, claim_id: str) -> Dict[str, Any]:
        """按 claim_id 读回一次提交的完整只读详情。

        判定顺序（顺序即契约，与 claim.py 一致）：
          1. 非教师              -> 403（先于任何查询，不泄露 claim 是否存在）
          2. claim 不存在        -> 404
          3. 跨租户 / 跨班       -> 403（绝不退化成 404）
          4. 正常                -> 200 + 锁定版本 + 各步骤实训文字 + 缺项标记
        """
        if not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ, "教师权限必需")
        key = str(claim_id or "").strip()
        if not key or len(key) > 64:
            raise ContractError(FailCode.FAIL_SCHEMA, "claim_id 非法")

        with self.Session() as s:
            claim = s.execute(select(TaskClaimRow).where(
                TaskClaimRow.claim_id == key)).scalars().first()
            if claim is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "unknown claim_id")
            if claim.tenant_id != ctx.tenant_id:
                raise ContractError(FailCode.FAIL_AUTHZ, "claim belongs to another tenant")
            if not ctx.has_class(claim.class_id):
                raise ContractError(FailCode.FAIL_AUTHZ, "claim belongs to another class")

            task = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == claim.task_version_id)).scalars().first()
            steps = task_steps(task) if task is not None else []
            events = s.execute(select(TrainingProgressEventRow).where(
                TrainingProgressEventRow.training_run_id == claim.training_run_id,
            ).order_by(TrainingProgressEventRow.id)).scalars().all()
            review = s.execute(select(TaskReviewRow).where(
                TaskReviewRow.claim_id == claim.claim_id)).scalars().first()
            student = s.execute(select(UserRow).where(
                UserRow.user_id == claim.user_id,
                UserRow.tenant_id == ctx.tenant_id)).scalars().first()

            missing = self._missing_step_nos(steps, events)
            return {
                "claim_id": claim.claim_id,
                "task_version_id": str(claim.task_version_id or ""),
                "version_no": int(getattr(task, "version", 0) or 0),
                "task_id": str(getattr(task, "task_id", "") or ""),
                "title": str((getattr(task, "title", "") or getattr(task, "goal", "")) or ""),
                "goal": str(getattr(task, "goal", "") or ""),
                "requirements": str(getattr(task, "requirements", "") or ""),
                "class_id": str(claim.class_id or ""),
                "class_key": canonical(claim.class_id),
                # 学生身份只给脱敏 hash + 展示名；明文 user_id 不出现在响应里。
                "student": {
                    "user_hash": user_hash(claim.user_id),
                    "name": ((student.display_name or student.username)
                             if student is not None else ""),
                },
                "status": str(claim.status or ""),
                "claimed_at": str(claim.claimed_at or ""),
                "submitted_at": str(claim.submitted_at or ""),
                "review": self._review_view(review),
                "steps": self._step_views(steps, events),
                "missing_steps": missing,
                "step_event_count": len(events),
                "complete": bool(steps) and not missing,
            }

    @staticmethod
    def _review_view(review) -> Any:
        """已有判定时回显（脱敏 hash，不含 reviewer_user_id / 学生 user_id）。"""
        if review is None:
            return None
        return {"verdict": review.verdict, "comment": review.comment,
                "reviewer_hash": review.reviewer_hash,
                "created_at": review.created_at}

    @staticmethod
    def _events_by_step(events) -> Dict[int, List[Any]]:
        grouped: Dict[int, List[Any]] = {}
        for event in events or []:
            try:
                no = int(event.step_no)
            except (TypeError, ValueError):
                continue
            grouped.setdefault(no, []).append(event)
        return grouped

    def _step_views(self, steps, events) -> List[Dict[str, Any]]:
        """把「任务版本定义的步骤」与「学生实际记录的事件」对齐成一张表。

        以**任务定义**为主轴而不是以事件为主轴：缺项标记的语义是"这一步没交"，
        只有先有完整步骤清单才可能判断缺了哪一步。事件里越界的 step_no（任务
        改版后步骤变少）不会凭空多出一行。
        """
        grouped = self._events_by_step(events)
        out: List[Dict[str, Any]] = []
        for step in steps:
            rows = grouped.get(int(step.step_no), [])
            out.append({
                "step_no": int(step.step_no),
                "title": step.title,
                "detail": step.detail,
                "submitted": bool(rows),
                "records": [{"event": e.event, "note": e.note,
                             "created_at": e.created_at} for e in rows],
            })
        return out

    def _missing_step_nos(self, steps, events) -> List[int]:
        """未填写的缺项步骤号（升序）。没有任何步骤定义时返回空列表。"""
        if not steps:
            return []
        grouped = self._events_by_step(events)
        return [int(st.step_no) for st in steps if not grouped.get(int(st.step_no))]

    # ------------------------------------------------------------------
    # GET /api/teacher/workbench 的待审队列（先筛后分页）
    # ------------------------------------------------------------------
    def submission_backlog(self, ctx: TrustedContext, aliases, *,
                           status: str = "", limit: int = 0,
                           offset: int = 0) -> Dict[str, Any]:
        """教师工作台的提交队列：**先在库里筛，再计数，最后才分页**。

        与旧实现的差别（PRD-02 的根因）
        ------------------------------
        旧实现 order_by(id.desc()).limit(200) 之后再让前端按 review is None
        数待办。200 条窗口外的一切都不可见，于是第 201 笔领取出现时，最早未审
        的那条掉出窗口，待审数被算成 0。

        现在：
          * 待审条件（status=submitted 且无核验行）先落到 SQL 的 WHERE 上；
          * pending_total 用 COUNT(*) 单独取，与分页无关；
          * 分页按 (submitted_at, claim_id) 稳定排序 —— submitted_at 相同的两条
            记录必须有确定顺序，否则翻页会重复或漏行。
        """
        if not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ, "教师权限必需")
        mode = backlog_status(status)
        size = backlog_limit(limit if limit else None)
        start = backlog_offset(offset)
        classes = list(aliases or [])

        with self.Session() as s:
            base = [TaskClaimRow.tenant_id == ctx.tenant_id,
                    TaskClaimRow.class_id.in_(classes or [""]),
                    TaskClaimRow.status == BACKLOG_CLAIM_STATUS]
            # 已核验的 claim_id 子查询：待审 = NOT IN 它，已审 = IN 它。
            reviewed = select(TaskReviewRow.claim_id)

            pending_where = base + [TaskClaimRow.claim_id.notin_(reviewed)]
            reviewed_where = base + [TaskClaimRow.claim_id.in_(reviewed)]

            if mode == BACKLOG_STATUS_PENDING:
                where = pending_where
            elif mode == BACKLOG_STATUS_REVIEWED:
                where = reviewed_where
            else:
                where = base

            pending_total = int(s.execute(
                select(func.count(TaskClaimRow.id)).where(*pending_where)).scalar_one())
            reviewed_total = int(s.execute(
                select(func.count(TaskClaimRow.id)).where(*reviewed_where)).scalar_one())
            total = int(s.execute(
                select(func.count(TaskClaimRow.id)).where(*where)).scalar_one())

            rows = s.execute(select(TaskClaimRow, PublishedTaskRow, TaskReviewRow, UserRow)
                .join(PublishedTaskRow, TaskClaimRow.task_version_id == PublishedTaskRow.task_version_id)
                .outerjoin(TaskReviewRow, TaskReviewRow.claim_id == TaskClaimRow.claim_id)
                .outerjoin(UserRow, (UserRow.user_id == TaskClaimRow.user_id)
                           & (UserRow.tenant_id == ctx.tenant_id))
                .where(*where)
                # 稳定排序：先按提交时间倒序（最新在前），再按 claim_id 兜底。
                .order_by(TaskClaimRow.submitted_at.desc(), TaskClaimRow.claim_id.desc())
                .limit(size).offset(start)).all()

            submissions = [{
                "claim_id": claim.claim_id,
                "version": claim.task_version_id,
                "version_no": int(getattr(task, "version", 0) or 0),
                "title": task.title or task.goal,
                "student": (user.display_name or user.username) if user else "",
                "student_hash": user_hash(claim.user_id),
                "class_id": str(claim.class_id or ""),
                "submitted_at": claim.submitted_at,
                "review": self._review_view(review),
            } for claim, task, review, user in rows]

            return {
                "submissions": submissions,
                "pending_total": pending_total,
                "reviewed_total": reviewed_total,
                "total": total,
                "returned": len(submissions),
                "limit": size,
                "offset": start,
                "has_more": start + len(submissions) < total,
                "status": mode,
            }


def expand_scope_ids(ctx: TrustedContext) -> List[str]:
    """把 ctx.class_scope_ids 展开成同一班的全部历史写法（只读兼容）。"""
    out: List[str] = []
    for cid in ctx.class_scope_ids or ():
        for x in expand(str(cid)) or [str(cid)]:
            if x and x not in out:
                out.append(x)
    return out
