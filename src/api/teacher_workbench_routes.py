"""Teacher workspace within the existing core and business services."""
import re
from uuid import uuid4

from pydantic import Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from src.auth.models import UserRow
from src.business.models import BookingRow, EquipmentRow, EquipmentUsageRow, RepairTicketRow
from src.contracts import ContractError, FailCode, Role, parse_tool_input
from src.contracts.class_ids import canonical, expand, expand_scope
from src.contracts.schemas import _Strict
from src.persistence.learning_models import CoursewareDraftRow, CoursewareRow
from src.persistence.models import (
    AuditRecordRow, CourseProjectRow, EnrollmentRow, LessonRow, PublishedTaskRow,
    PlanRow, TaskClaimRow, TaskReviewRow,
)
from src.shared.timeutil import now_iso_utc
from src.tasks.reader import TeacherSubmissionReader

PREFIX = "/api/teacher/workbench"
CLASSES = re.compile(r"/api/teacher/classes/([A-Za-z0-9_-]{1,64})/(students|enrollments)")
COURSEWARE = re.compile(r"/api/teacher/lessons/([A-Za-z0-9_-]{1,64})/courseware(?:/(publish))?")
REVIEW = re.compile(r"/api/student/tasks/([A-Za-z0-9_-]{1,64})/review")
#: TO-05 / PRD-01：按 claim_id 读回一次提交的只读详情。
SUBMISSION = re.compile(r"/api/teacher/submissions/([A-Za-z0-9_-]{1,64})")


class PageInput(_Strict):
    title: str = Field(min_length=1, max_length=200)
    lead: str = Field(min_length=1, max_length=1000)
    points: list[str] = Field(max_length=12)


class MaterialInput(_Strict):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=2000)


class DeckInput(_Strict):
    revision: int = Field(ge=0, strict=True)
    source: str = Field(min_length=1, max_length=160)
    pages: list[PageInput] = Field(min_length=1, max_length=48)
    materials: list[MaterialInput] = Field(default_factory=list, max_length=24)


class Workbench:
    def __init__(self, session_factory, practice):
        self.Session = session_factory
        self.practice = practice
        # TO-05：教师只读详情与待审队列走独立 reader，只 SELECT，绝不写。
        self.reader = TeacherSubmissionReader(session_factory)

    @staticmethod
    def teacher(ctx):
        if not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ, "教师权限必需")

    def classes(self, ctx):
        with self.Session() as s:
            ids = set(s.scalars(select(EnrollmentRow.class_id).where(
                EnrollmentRow.tenant_id == ctx.tenant_id)))
            ids.update(s.scalars(select(CourseProjectRow.class_id).where(
                CourseProjectRow.tenant_id == ctx.tenant_id)))
        return sorted({canonical(cid) for cid in ids if ctx.has_class(cid)})

    def scope(self, ctx, class_id):
        self.teacher(ctx)
        if not class_id or not ctx.has_class(class_id) or canonical(class_id) not in self.classes(ctx):
            raise ContractError(FailCode.FAIL_AUTHZ, "班级不在任课范围")
        return expand(class_id)

    def _audit(self, session, ctx, record, action):
        session.add(AuditRecordRow(record_id=record, operation_id="TW-" + uuid4().hex,
                                   actor_hash=ctx.user_hash(), action=action,
                                   trace_id=ctx.trace_id, created_at=now_iso_utc()))

    def _roster(self, ctx, aliases):
        with self.Session() as s:
            rows = s.execute(select(EnrollmentRow, UserRow).outerjoin(UserRow,
                (UserRow.user_id == EnrollmentRow.user_id) & (UserRow.tenant_id == ctx.tenant_id))
                .where(EnrollmentRow.tenant_id == ctx.tenant_id, EnrollmentRow.class_id.in_(aliases),
                       EnrollmentRow.role == Role.STUDENT.value).order_by(EnrollmentRow.user_id))
            return list({row.user_id: {"student_id": row.user_id,
                                      "name": (user.display_name or user.username) if user else row.user_id,
                                      "status": user.status if user else "legacy"}
                         for row, user in rows}.values())

    def _enroll(self, ctx, class_id, aliases, body):
        login = str(body.get("username") or "").strip().lower()
        if not login or len(login) > 128:
            raise ContractError(FailCode.FAIL_SCHEMA, "请输入学生账号")
        with self.Session() as s:
            user = s.scalar(select(UserRow).where(UserRow.username == login,
                UserRow.tenant_id == ctx.tenant_id, UserRow.role == Role.STUDENT.value, UserRow.status == "active"))
            if user is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "本租户的可用学生账号不存在")
            student = user.user_id
            found = s.scalar(select(EnrollmentRow.id).where(EnrollmentRow.user_id == student,
                EnrollmentRow.tenant_id == ctx.tenant_id, EnrollmentRow.class_id.in_(aliases),
                EnrollmentRow.role == Role.STUDENT.value).limit(1))
            if found is not None:
                return 200, {"student_id": student, "created": False}
            s.add(EnrollmentRow(user_id=student, tenant_id=ctx.tenant_id, class_id=canonical(class_id), role="student"))
            self._audit(s, ctx, student, "TEACHER_ENROLL_STUDENT")
            try:
                s.commit()
            except IntegrityError as exc:
                s.rollback()
                found = s.scalar(select(EnrollmentRow.id).where(EnrollmentRow.user_id == student,
                    EnrollmentRow.tenant_id == ctx.tenant_id, EnrollmentRow.class_id == canonical(class_id),
                    EnrollmentRow.role == "student"))
                if found is not None:
                    return 200, {"student_id": student, "created": False}
                raise ContractError(FailCode.FAIL_VERSION_CONFLICT, "学籍记录冲突") from exc
            return 201, {"student_id": student, "created": True}

    def _courses(self, ctx, aliases):
        with self.Session() as s:
            rows = s.execute(select(CourseProjectRow, LessonRow).outerjoin(LessonRow,
                (LessonRow.project_id == CourseProjectRow.project_id) & (LessonRow.tenant_id == ctx.tenant_id)
                & LessonRow.class_id.in_(aliases)).where(CourseProjectRow.tenant_id == ctx.tenant_id,
                CourseProjectRow.class_id.in_(aliases)).order_by(CourseProjectRow.course_code, LessonRow.sequence_no, LessonRow.id))
            result = {}
            for course, lesson in rows:
                item = result.setdefault(course.project_id, {"project_id": course.project_id,
                    "course_code": course.course_code, "title": course.title, "lessons": []})
                if lesson:
                    item["lessons"].append({"lesson_id": lesson.lesson_id, "title": lesson.title,
                                           "sequence_no": lesson.sequence_no, "scheduled_at": lesson.scheduled_at})
            return list(result.values())

    def _plans(self, ctx, aliases):
        with self.Session() as s:
            rows = s.scalars(select(PlanRow).join(LessonRow, LessonRow.lesson_id == PlanRow.lesson_id)
                .where(LessonRow.tenant_id == ctx.tenant_id, LessonRow.class_id.in_(aliases),
                       PlanRow.class_id.in_(aliases)).order_by(PlanRow.id.desc()).limit(100))
            return [{"id": p.plan_id, "title": p.title, "status": p.status,
                     "revision": p.current_revision_no} for p in rows]

    def _submissions(self, ctx, aliases, query):
        """教师待审队列：**先按状态筛选，再计数，最后分页**（TO-05 / PRD-02）。

        旧实现的根因（PRD-02）
        ----------------------
        先 order_by(id.desc()).limit(200)，再由前端按 review is None 数待办。
        200 条窗口之外的一切都不可见，于是班级产生第 201 笔领取时，最早未审的
        那条掉出窗口，工作台待审数被算成 0 —— 看起来"没有待办"，事实是"有一条
        没人审"。

        现在把筛选、计数、分页三步全部交给 reader.submission_backlog()，
        pending_total 由独立的 COUNT(*) 得出，与当前页大小、偏移完全无关。

        向后兼容：原有 submissions 字段与每行字段（claim_id / version / title /
        student / submitted_at / review）逐字节保持不变，新增字段一律为增量扩展，
        前端 TO-06 之前的老代码仍能按原样渲染。
        """
        page = self.reader.submission_backlog(
            ctx, aliases, status=query.get("status"),
            limit=query.get("limit"), offset=query.get("offset"))
        return page["submissions"], page

    def _submission_detail(self, ctx, claim_id):
        """按 claim_id 读回锁定版本与各步骤实训原文（TO-05 / PRD-01）。"""
        return self.reader.submission_detail(ctx, claim_id)

    @staticmethod
    def _review_view(review):
        return {"verdict": review.verdict, "comment": review.comment} if review else None

    def _student_review(self, ctx, version):
        if ctx.role != Role.STUDENT:
            raise ContractError(FailCode.FAIL_AUTHZ, "学生权限必需")
        with self.Session() as s:
            review = s.scalar(select(TaskReviewRow).join(TaskClaimRow,
                TaskClaimRow.claim_id == TaskReviewRow.claim_id).where(
                TaskClaimRow.tenant_id == ctx.tenant_id, TaskClaimRow.user_id == ctx.user_id,
                TaskClaimRow.task_version_id == version, TaskClaimRow.class_id.in_(expand_scope(ctx.class_scope_ids))))
            return {"review": self._review_view(review)}

    def _assets(self, ctx, aliases):
        classes = set(aliases) & set(self.practice.confirmed(ctx))
        with self.practice.ext.Session() as s:
            equipment = s.scalars(select(EquipmentRow).where(EquipmentRow.class_id.in_(classes))
                                  .order_by(EquipmentRow.name)).all()
            tickets = s.scalars(select(RepairTicketRow).where(
                RepairTicketRow.equipment_id.in_([e.equipment_id for e in equipment])).order_by(RepairTicketRow.id.desc())).all()
            usage = s.scalars(select(EquipmentUsageRow).where(
                EquipmentUsageRow.class_id.in_(classes)).order_by(EquipmentUsageRow.id.desc()).limit(200)).all()
            pending = s.scalar(select(func.count(BookingRow.id)).where(
                BookingRow.class_id.in_(classes), BookingRow.status == "pending"))
            return {"pending_bookings": pending, "equipment": [{"id": e.equipment_id, "name": e.name, "status": e.status} for e in equipment],
                    "tickets": [{"id": t.ticket_id, "equipment": t.equipment_id, "status": t.status,
                                 "description": t.description} for t in tickets],
                    "usage": [{"id": u.usage_id, "booking": u.booking_id, "resource": u.resource_id,
                               "status": u.status, "started_at": u.started_at} for u in usage]}

    def _deck(self, method, ctx, lesson_id, publish, body):
        self.teacher(ctx)
        with self.Session() as s:
            if method == "POST" and s.bind.dialect.name == "sqlite":
                s.execute(text("BEGIN IMMEDIATE"))
            lesson = s.scalar(select(LessonRow).where(LessonRow.lesson_id == lesson_id,
                                                       LessonRow.tenant_id == ctx.tenant_id))
            if lesson is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "课次不存在")
            if not ctx.has_class(lesson.class_id):
                raise ContractError(FailCode.FAIL_AUTHZ, "课次不在任课范围")
            if method == "POST" and s.bind.dialect.name != "sqlite":
                s.execute(select(LessonRow.id).where(LessonRow.lesson_id == lesson_id).with_for_update())
            draft = s.get(CoursewareDraftRow, lesson_id)
            deck = s.get(CoursewareRow, lesson_id)
            current = draft or deck
            version = draft.revision if draft else 0
            if method == "GET" and not publish:
                return {"revision": version, "source": current.source if current else "",
                        "pages": current.pages if current else [], "materials": current.materials if current else [],
                        "has_draft": draft is not None,
                        "published_revision": draft.published_revision if draft else 0}
            if type(body.get("revision")) is not int or body["revision"] != version:
                raise ContractError(FailCode.FAIL_VERSION_CONFLICT, "课件草稿已更新，请刷新后重试")
            if publish:
                if draft is None:
                    raise ContractError(FailCode.FAIL_NOT_FOUND, "请先保存课件草稿")
                if draft.published_revision == version:
                    return {"revision": version, "published": True}
                s.merge(CoursewareRow(lesson_id=lesson_id, source=draft.source, pages=draft.pages,
                                      materials=draft.materials))
                draft.published_revision = version
            else:
                data = parse_tool_input(DeckInput, body)
                if any(len(item) > 500 for page in data.pages for item in page.points):
                    raise ContractError(FailCode.FAIL_SCHEMA, "每条课件要点最多 500 字")
                values = data.model_dump(exclude={"revision"})
                if draft is None:
                    s.add(CoursewareDraftRow(lesson_id=lesson_id, revision=1, published_revision=0, **values))
                else:
                    for key, value in values.items():
                        setattr(draft, key, value)
                    draft.revision += 1
                version += 1
            self._audit(s, ctx, lesson_id, "TEACHER_PUBLISH_COURSEWARE" if publish else "TEACHER_SAVE_COURSEWARE")
            try:
                s.commit()
            except IntegrityError as exc:
                raise ContractError(FailCode.FAIL_VERSION_CONFLICT, "课件草稿已更新，请刷新后重试") from exc
            return {"revision": version, "published": bool(publish)}

    def dispatch(self, method, path, query, ctx, body):
        # TO-05 / PRD-01：教师按 claim_id 读回一次提交的只读详情。
        # 放在最前面是因为它自带完整鉴权（非教师 403 / 跨班 403 / 不存在 404），
        # 不依赖下面的 PREFIX 分支，也不与任何既有路径前缀重叠。
        match = SUBMISSION.fullmatch(path)
        if match and method == "GET":
            return 200, self._submission_detail(ctx, match[1])
        match = REVIEW.fullmatch(path)
        if match and method == "GET":
            return 200, self._student_review(ctx, match[1])
        match = CLASSES.fullmatch(path)
        if match:
            cid, action = match.groups()
            aliases = self.scope(ctx, cid)
            if (method, action) == ("GET", "students"):
                return 200, {"students": self._roster(ctx, aliases)}
            if (method, action) == ("POST", "enrollments"):
                return self._enroll(ctx, cid, aliases, body)
            return None
        match = COURSEWARE.fullmatch(path)
        if match and method in ("GET", "POST"):
            if method == "GET" and match[2]:
                return None
            return 200, self._deck(method, ctx, match[1], match[2], body)
        if method != "GET" or path not in (PREFIX, "/api/teacher/classes", "/api/teacher/courses"):
            return None
        self.teacher(ctx)
        if path == "/api/teacher/classes":
            return 200, {"classes": self.classes(ctx)}
        aliases = self.scope(ctx, query.get("class_id"))
        if path == "/api/teacher/courses":
            return 200, {"courses": self._courses(ctx, aliases), "plans": self._plans(ctx, aliases)}
        # 先筛后分页：submissions 与 pending_total 来自同一次筛选口径，
        # 因此"列表里有几条待审"与"待审总数"不可能对不上。
        rows, page = self._submissions(ctx, aliases, query)
        return 200, {**page, "submissions": rows, **self._assets(ctx, aliases)}
