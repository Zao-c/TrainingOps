# -*- coding: utf-8 -*-
"""WP01-A（TA-01）：课次与正式任务版本。

业务问题
--------
TA-01 之前，「一个已发布任务行」同时是「课次」「内容版本」「学生可见的发布记录」。
于是同一课次的第二版只能原地 UPDATE 那一行，而学生的 task_claims /
training_runs 正引用着它 —— 一次改版就把「学生当初领到什么」改写了。
WP01 要求「同课次 v1/v2 可独立回读，旧学生领取继续指向 v1」，这个形状做不到。

本模块补的是**身份层**，不重复内容层：

    course_projects        这门课在这个班是谁的（稳定）
    lessons                哪一次课（跨版本稳定）
    lesson_task_versions   该课次第几次正式发布，指向哪一行内容

内容永远在 published_tasks 的那一行里，并且发布后冻结 —— 发布是 INSERT 新行
（见 src/tasks/publish.py），不是 UPDATE 旧行。因此修订表只存引用，不存快照：
多存一份 title/steps 就是第二份真相，两份一旦漂移，学生的历史就没有确定答案。

写入口
------
    create_lesson()        -> 新建/复用课程项目 + 新建课次（无版本）
    publish_revision()     -> 把一次**已发布**的任务挂成该课次的下一修订
    adopt_legacy_task()    -> 把一条历史已发布任务显式登记为某课次的第 1 修订

读入口
------
    get_lesson()           -> 课次当前生效修订 + 全部修订号
    list_revisions()       -> 某课次的全部修订（v1、v2 各自独立可读）
    get_revision()         -> 单个修订
    current_for_class()    -> 某班当前生效的课次任务
                              **注意：目前还没有调用方**。学生默认读路径仍是
                              repository.get_lesson_task（按班级最大 version）。
                              接入它需要在 /api/lesson 上做一次契约变更并补
                              兼容用例，见 rounds/TA-02.md 的待办。

身份与授权
----------
身份**只**来自 TrustedContext（服务端由 X-Session-Token 解析注入）。本模块
不接受 user_id / role / tenant_id 参数。所有班级一律经过 canonical() 落库，
读侧仍由 ctx.has_class() 判定 —— 跨班是 403，不是 404。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import (
    ContractError, CreateLessonInput, FailCode, LessonTaskVersionView, LessonView,
    TrustedContext,
)
from src.contracts.class_ids import canonical, expand
from src.shared.hashing import user_hash
from src.shared.ids import new_business_id
from src.shared.timeutil import now_iso_utc
from src.persistence.models import (
    CourseProjectRow, LessonRow, LessonTaskVersionRow, PublishedTaskRow,
)

#: 修订状态（冻结字符串，验收按此断言）。
REVISION_PUBLISHED = "published"
REVISION_SUPERSEDED = "superseded"

#: 审计动作名（冻结）。
ACTION_CREATE_LESSON = "TEACHER_CREATE_LESSON"
ACTION_PUBLISH_REVISION = "TEACHER_PUBLISH_LESSON_REVISION"
ACTION_SUPERSEDE_REVISION = "TEACHER_SUPERSEDE_LESSON_REVISION"
ACTION_ADOPT_LEGACY = "TEACHER_ADOPT_LEGACY_TASK"


def _now() -> str:
    return now_iso_utc()


def _new_id(prefix: str) -> str:
    return new_business_id(prefix)


def _require_teacher_scope(ctx: TrustedContext, class_id: str) -> str:
    """教师 + 班级作用域校验，返回规范化班级 ID。

    顺序与 src/tasks/publish.py 保持一致：先判角色（403），再判班级（403）。
    两条都是"越权"，绝不用 404 掩盖。
    """
    if not ctx.is_teacher():
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "only a teacher/admin may manage lessons")
    if not ctx.has_class(class_id):
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "class_id is not in the teacher's class_scope_ids")
    return canonical(str(class_id))


def _class_alias_ids(class_id: str) -> List[str]:
    """canonical 班级 ID 的全部已知写法（读兼容，不扩大权限）。"""
    cid = canonical(str(class_id))
    return expand(cid) or [cid]


class LessonService:
    """课次与正式版本的唯一写入口。一个实例 = 一个 sessionmaker。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ------------------------------------------------------------------
    # 读：课次
    # ------------------------------------------------------------------
    def get_lesson(self, ctx: TrustedContext, lesson_id: str) -> Dict[str, Any]:
        """课次的当前状态（含当前生效修订与全部修订号）。

        不存在 -> 404；存在但跨班 -> 403（顺序不可颠倒）。
        """
        with self.Session() as s:
            lesson = self._load_lesson(s, lesson_id)
            if lesson.tenant_id and lesson.tenant_id != ctx.tenant_id:
                raise ContractError(FailCode.FAIL_AUTHZ, "lesson belongs to another tenant")
            class_id = _require_teacher_scope(ctx, lesson.class_id)
            return self._lesson_view(s, lesson, class_id)

    def list_lessons(self, ctx: TrustedContext, class_id: str = "") -> List[Dict[str, Any]]:
        """教师查看本班课次（按项目、课次顺序）。"""
        if not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "only a teacher/admin may list lessons")
        if class_id:
            ids = [canonical(_require_teacher_scope(ctx, class_id))]
        else:
            ids = []
            for c in ctx.class_scope_ids or ():
                for x in _class_alias_ids(str(c)):
                    if x and x not in ids:
                        ids.append(x)
            if not ids:
                return []
        with self.Session() as s:
            lessons = s.execute(select(LessonRow).where(
                LessonRow.class_id.in_(ids), or_(LessonRow.tenant_id == ctx.tenant_id,
                    LessonRow.tenant_id == ""))).scalars().all()
            lessons = sorted(lessons, key=lambda r: (r.project_id or "", r.sequence_no or 0,
                                                     r.created_at or "", r.id or 0))
            return [self._lesson_view(s, r, canonical(r.class_id)) for r in lessons]

    def list_revisions(self, ctx: TrustedContext, lesson_id: str) -> List[Dict[str, Any]]:
        """某课次的全部修订（升序）。v1 与 v2 各自独立可读。"""
        with self.Session() as s:
            lesson = self._load_lesson(s, lesson_id)
            if lesson.tenant_id and lesson.tenant_id != ctx.tenant_id:
                raise ContractError(FailCode.FAIL_AUTHZ, "lesson belongs to another tenant")
            _require_teacher_scope(ctx, lesson.class_id)
            rows = s.execute(select(LessonTaskVersionRow).where(
                LessonTaskVersionRow.lesson_id == lesson.lesson_id)).scalars().all()
            rows = sorted(rows, key=lambda r: int(r.revision_no or 0))
            return [self._revision_view(s, r) for r in rows]

    # ------------------------------------------------------------------
    # 写：课次
    # ------------------------------------------------------------------
    def create_lesson(self, ctx: TrustedContext,
                      payload: CreateLessonInput) -> Dict[str, Any]:
        """新建课次（同时按需复用/创建课程项目）。

        项目身份 = (class_id, course_code, title)。同一个班同一门课再建一次课次
        必须落到**同一个项目**，否则「这是哪一门课」会被拆成两个项目。
        """
        class_id = _require_teacher_scope(ctx, payload.class_id)
        now = _now()
        with self.Session() as s:
            try:
                project = s.execute(select(CourseProjectRow).where(
                    CourseProjectRow.class_id == class_id,
                    CourseProjectRow.course_code == (payload.course_code or ""),
                    CourseProjectRow.title == payload.project_title)).scalars().first()
                if project is None:
                    project = CourseProjectRow(
                        project_id=_new_id("CP-"), class_id=class_id,
                        course_code=payload.course_code or "",
                        title=payload.project_title,
                        tenant_id=ctx.tenant_id, created_by=ctx.user_id,
                        created_at=now)
                    s.add(project)
                    s.flush()
                lesson = LessonRow(
                    lesson_id=_new_id("LSN-"), project_id=project.project_id,
                    class_id=class_id, title=payload.lesson_title,
                    sequence_no=int(payload.sequence_no or 0),
                    scheduled_at=payload.scheduled_at or "",
                    tenant_id=ctx.tenant_id, created_by=ctx.user_id,
                    created_at=now)
                s.add(lesson)
                s.add(self._audit(ctx, lesson.lesson_id, ACTION_CREATE_LESSON, now))
                s.commit()
            except ContractError:
                s.rollback()
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(FailCode.FAIL_DB,
                                    "create_lesson failed and rolled back: " + str(exc))
            return self._lesson_view(s, lesson, class_id)

    # ------------------------------------------------------------------
    # 写：把一次已发布的任务挂成课次的下一修订
    # ------------------------------------------------------------------
    def publish_revision(self, ctx: TrustedContext, lesson_id: str, task_id: str,
                         *, require_empty: bool = False) -> Dict[str, Any]:
        """把 task_id 这次**已发布的**任务登记为该课次的下一修订。

        前置条件（顺序刻意固定）：
          1. 课次存在且属于本班（404 先于 403）；
          2. 任务行存在，且确已发布（草稿不能成为正式版本 -> 409）；
          3. 该任务属于同一课次班级（跨班 -> 403）；
          4. 该 task_version_id 还没有修订（重复挂载 -> 409，不是幂等重放：
             同一个内容产生两条修订会让 "这是第几版" 出现两个答案）。

        副作用（同一事务）：
          * 旧修订 published -> superseded（内容与编号不变，只改变"是否当前"）；
          * 插入 revision_no = max + 1 的新修订；
          * 审计一行。
        UNIQUE(lesson_id, revision_no) 是并发下的最终防线。
        """
        now = _now()
        op_class: Optional[str] = None
        with self.Session() as s:
            lesson = self._load_lesson(s, lesson_id)
            if lesson.tenant_id and lesson.tenant_id != ctx.tenant_id:
                raise ContractError(FailCode.FAIL_AUTHZ, "lesson belongs to another tenant")
            class_id = _require_teacher_scope(ctx, lesson.class_id)
            op_class = class_id

            if require_empty:
                # 前提在本事务内复核：先锁住该课次已有的修订行，再数一遍。
                # 只靠调用方先查一次，两步之间可能已经有别人挂上修订。
                s.execute(select(LessonTaskVersionRow.id).where(
                    LessonTaskVersionRow.lesson_id == lesson.lesson_id
                ).with_for_update()).scalars().all()
                used = s.execute(select(func.count(LessonTaskVersionRow.id)).where(
                    LessonTaskVersionRow.lesson_id == lesson.lesson_id)).scalar_one()
                if int(used or 0) > 0:
                    raise ContractError(
                        FailCode.FAIL_VERSION_CONFLICT,
                        "lesson already has revisions; adopt_legacy_task only seeds "
                        "an empty lesson",
                        detail={"lesson_id": lesson_id,
                                "revision_count": int(used)})

            task = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == task_id)).scalars().first()
            if task is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown task_id: " + str(task_id))
            status = task.status or "published"
            if status != "published":
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "only a published task can become a lesson revision "
                    "(current status: " + status + ")",
                    detail={"task_id": task_id, "status": status})
            if canonical(str(task.class_id)) != class_id:
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "task belongs to another class and cannot be "
                                    "attached to this lesson")
            if not task.task_version_id:
                raise ContractError(FailCode.FAIL_DB,
                                    "published task has no task_version_id")

            existing = s.execute(select(LessonTaskVersionRow).where(
                LessonTaskVersionRow.task_version_id == task.task_version_id)).scalars().first()
            if existing is not None:
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "this task version is already a revision of a lesson",
                    detail={"lesson_id": existing.lesson_id,
                            "revision_no": int(existing.revision_no or 0)})

            max_no = s.execute(select(func.max(LessonTaskVersionRow.revision_no)).where(
                LessonTaskVersionRow.lesson_id == lesson.lesson_id)).scalar()
            revision_no = int(max_no or 0) + 1

            try:
                # 旧修订只改变生命周期，绝不改写内容/编号。
                s.execute(
                    LessonTaskVersionRow.__table__.update().where(
                        LessonTaskVersionRow.lesson_id == lesson.lesson_id,
                        LessonTaskVersionRow.status == REVISION_PUBLISHED,
                    ).values(status=REVISION_SUPERSEDED))
                row = LessonTaskVersionRow(
                    revision_id=_new_id("LTV-"), lesson_id=lesson.lesson_id,
                    class_id=class_id, revision_no=revision_no,
                    task_version_id=task.task_version_id,
                    published_task_id=task.published_task_id or "",
                    source_task_id=task.task_id or "",
                    status=REVISION_PUBLISHED, published_by=ctx.user_id,
                    published_at=task.published_at or now, created_at=now)
                s.add(row)
                # 历史登记与常规发版用不同审计动作：事后能区分"这是教师主动
                # 为新内容发版"与"这是把一条历史任务补登到课次"。
                action = (ACTION_ADOPT_LEGACY if require_empty
                          else ACTION_PUBLISH_REVISION)
                s.add(self._audit(ctx, row.revision_id, action, now))
                s.commit()
            except IntegrityError as exc:
                s.rollback()
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "concurrent revision publish detected; lesson revision already advanced",
                    detail={"lesson_id": lesson_id, "reason": str(exc)})
            except ContractError:
                s.rollback()
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(FailCode.FAIL_DB,
                                    "publish_revision failed and rolled back: " + str(exc))
            return self._revision_view(s, row)

    # ------------------------------------------------------------------
    # 写：显式登记一条历史已发布任务（不做 SQL 回填）
    # ------------------------------------------------------------------
    def adopt_legacy_task(self, ctx: TrustedContext, lesson_id: str, task_id: str) -> Dict[str, Any]:
        """把一条历史（WP01 之前）已发布任务显式登记为课次的第 1 修订。

        为什么不在迁移里自动回填：
          历史行从未记录它属于哪一课次，SQL 无法推断。凭空编一个课次就是伪造
          历史，而且会让「v1 到底是哪一课」不可复核。因此采用显式、可审计的
          登记动作：谁登记的、登记到哪个课次，都有审计行。

        与 publish_revision 的差别只有一个：允许 lesson 当前为空，登记为第 1 修订。
        """
        # 单事务完成"校验课次为空 + 登记第 1 修订"。
        #
        # 旧实现先开一个会话查空课次、关掉，再调 publish_revision 另开会话写入；
        # 两步之间别的请求可以先挂上一条修订，于是"只给空课次补第 1 版"这个
        # 前提在写入时已经不成立 —— 典型的 check-then-act 竞态。
        # 这里把前提作为**写入事务内的条件**传给底层，由它带着锁复核。
        return self.publish_revision(ctx, lesson_id, task_id, require_empty=True)

    # ------------------------------------------------------------------
    # 读：学生视角的当前正式版本
    # ------------------------------------------------------------------
    def current_for_class(self, ctx: TrustedContext, class_id: str = "") -> Optional[Dict[str, Any]]:
        """本班当前生效的课次任务（学生读侧入口）。

        只返回 status='published' 的修订；没有任何修订时返回 None（调用方
        应继续沿用既有 published_tasks 读路径，而不是报错）。
        作用域永远来自 ctx：显式传 class_id 也必须在作用域内。
        """
        if class_id:
            target = canonical(class_id)
            if not ctx.has_class(target):
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "class_id is not in the caller's class_scope_ids")
            ids = [target]
        else:
            ids = []
            for c in ctx.class_scope_ids or ():
                for x in _class_alias_ids(str(c)):
                    if x and x not in ids:
                        ids.append(x)
            if not ids:
                return None
        with self.Session() as s:
            rows = s.execute(select(LessonTaskVersionRow).where(
                LessonTaskVersionRow.class_id.in_(ids),
                LessonTaskVersionRow.status == REVISION_PUBLISHED)).scalars().all()
            if not rows:
                return None
            rows = sorted(rows, key=lambda r: (r.published_at or "", r.id or 0))
            return self._revision_view(s, rows[-1])

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    @staticmethod
    def _load_lesson(s: Session, lesson_id: str) -> LessonRow:
        row = s.execute(select(LessonRow).where(
            LessonRow.lesson_id == lesson_id)).scalars().first()
        if row is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "unknown lesson_id: " + str(lesson_id))
        return row

    @staticmethod
    def _audit(ctx: TrustedContext, record_id: str, action: str, now: str):
        from src.persistence.models import AuditRecordRow
        return AuditRecordRow(
            record_id=record_id, operation_id=_new_id("OP-LESSON-"),
            actor_hash=ctx.user_hash(), action=action,
            trace_id=ctx.trace_id, created_at=now)

    @staticmethod
    def _project(s: Session, project_id: str) -> Optional[CourseProjectRow]:
        return s.execute(select(CourseProjectRow).where(
            CourseProjectRow.project_id == project_id)).scalars().first()

    def _lesson_view(self, s: Session, lesson: LessonRow, class_id: str) -> Dict[str, Any]:
        project = self._project(s, lesson.project_id)
        rows = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == lesson.lesson_id)).scalars().all()
        rows = sorted(rows, key=lambda r: int(r.revision_no or 0))
        current = [r for r in rows if r.status == REVISION_PUBLISHED]
        cur = current[-1] if current else None
        return LessonView(
            lesson_id=lesson.lesson_id,
            project_id=lesson.project_id,
            class_id=class_id,
            course_code=(project.course_code if project else "") or "",
            project_title=(project.title if project else "") or "",
            lesson_title=lesson.title or "",
            sequence_no=int(lesson.sequence_no or 0),
            scheduled_at=lesson.scheduled_at or "",
            current_task_version_id=(cur.task_version_id if cur else ""),
            current_published_task_id=(cur.published_task_id if cur else ""),
            current_revision_no=(int(cur.revision_no) if cur else 0),
            revision_nos=[int(r.revision_no or 0) for r in rows],
            created_at=lesson.created_at or "",
        ).model_dump()

    @staticmethod
    def _revision_view(s: Session, row: LessonTaskVersionRow) -> Dict[str, Any]:
        return LessonTaskVersionView(
            revision_id=row.revision_id,
            lesson_id=row.lesson_id,
            class_id=row.class_id,
            revision_no=int(row.revision_no or 0),
            task_version_id=row.task_version_id,
            published_task_id=row.published_task_id or "",
            source_task_id=row.source_task_id or "",
            status=row.status or REVISION_PUBLISHED,
            published_at=row.published_at or "",
            published_by_hash=user_hash(row.published_by) if row.published_by else "",
            created_at=row.created_at or "",
        ).model_dump()
