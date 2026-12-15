"""Learner course and current task projections from the teaching domain."""
import json

from sqlalchemy import and_, or_, select

from src.contracts.class_ids import canonical, expand, expand_scope
from src.contracts.enums import Role, FailCode
from src.contracts.errors import ContractError
from src.persistence.learning_models import CoursewareRow, ReadingRow
from src.persistence.models import (
    CourseProjectRow, EnrollmentRow, LessonRow, LessonTaskVersionRow,
    PublishedTaskRow, TaskClaimRow,
)


def _class_ids(session, ctx):
    enrollments = session.scalars(select(EnrollmentRow.class_id).where(
        EnrollmentRow.tenant_id == ctx.tenant_id,
        EnrollmentRow.user_id == ctx.user_id,
        EnrollmentRow.role == Role.STUDENT.value,
    ))
    return sorted({canonical(class_id) for class_id in enrollments if ctx.has_class(class_id)})


def _progress(lessons):
    states = [lesson["task"]["state"] for lesson in lessons]
    return {"total": len(states), "submitted": states.count("submitted"),
            "claimed": states.count("claimed")}


def require_student_course(session, ctx, project_id):
    if ctx.role != Role.STUDENT:
        raise ContractError(FailCode.FAIL_AUTHZ, "student role required")
    project = session.scalar(select(CourseProjectRow).where(
        CourseProjectRow.tenant_id == ctx.tenant_id, CourseProjectRow.project_id == project_id,
    ))
    if project is None:
        raise ContractError(FailCode.FAIL_NOT_FOUND, "course not found")
    if canonical(project.class_id) not in _class_ids(session, ctx):
        raise ContractError(FailCode.FAIL_AUTHZ, "course outside student scope")
    return project


def read_learning(session_factory, ctx, project_id=None):
    if ctx.role != Role.STUDENT:
        raise ContractError(FailCode.FAIL_AUTHZ, "student role required")
    with session_factory() as session:
        if project_id is not None:
            return _course(session, ctx, require_student_course(session, ctx, project_id))
        class_ids = _class_ids(session, ctx)
        in_tenant = select(CourseProjectRow).where(CourseProjectRow.tenant_id == ctx.tenant_id)
        projects = list(session.scalars(in_tenant.where(
            CourseProjectRow.class_id.in_(expand_scope(class_ids)),
        ).order_by(CourseProjectRow.course_code, CourseProjectRow.project_id)))
        # TO-03 / PERF-02：可见课程只查一次（project_id IN 批量），不再逐门课各查一次。
        # 课程顺序沿用上面的 order_by；每门课的组装仍走 _course()，返回结构逐字段不变。
        grouped = _batch_lesson_entries(session, ctx, projects)
        courses = [_course(session, ctx, project, grouped.get(project.project_id, []))
                   for project in projects]
        active = [(course, lesson) for course in courses for lesson in course["lessons"]
                  if lesson["task"]["state"] == "claimed"]
        resume = None
        available = {lesson["lesson_id"]: (course, lesson) for course in courses
                     for lesson in course["lessons"] if lesson["has_courseware"]}
        if available:
            bookmark = session.scalar(select(ReadingRow).where(
                ReadingRow.tenant_id == ctx.tenant_id, ReadingRow.user_id == ctx.user_id,
                ReadingRow.lesson_id.in_(available),
            ).order_by(ReadingRow.updated_at.desc(), ReadingRow.lesson_id).limit(1))
            if bookmark is not None:
                course, lesson = available[bookmark.lesson_id]
                resume = {"project_id": course["project_id"], "course_title": course["title"],
                          "lesson_id": lesson["lesson_id"], "lesson_title": lesson["title"],
                          "kind": "courseware", "page": bookmark.page}
        if resume is None and active:
            course, lesson = max(active, key=lambda item: item[1]["task"]["claimed_at"] or "")
            resume = {"project_id": course["project_id"], "course_title": course["title"],
                      "lesson_id": lesson["lesson_id"], "lesson_title": lesson["title"]}
        return {
            "class_ids": class_ids,
            "courses": [{key: value for key, value in course.items() if key != "lessons"}
                        for course in courses],
            "resume": resume,
            "progress": _progress([lesson for course in courses for lesson in course["lessons"]]),
        }


def lesson_entries(session, ctx, project, lesson_id=None):
    """Read a single course through the shared scoped lesson query."""
    return _batch_lesson_entries(session, ctx, [project], lesson_id=lesson_id).get(
        project.project_id, [])


def _entry(lesson, revision, task, claim, deck_id):
    """Build the public lesson and current task projection."""
    return {
        "lesson_id": lesson.lesson_id, "title": lesson.title,
        "has_courseware": deck_id is not None,
        "sequence_no": lesson.sequence_no, "scheduled_at": lesson.scheduled_at or None,
        "task": {"version_id": task.task_version_id, "title": task.title or lesson.title,
                 "goal": task.goal, "steps": json.loads(task.steps_json or "[]"),
                 "revision": revision.revision_no,
                 "state": claim.status if claim else "not_started",
                 "claimed_at": claim.claimed_at if claim else None},
    }


def _batch_lesson_entries(session, ctx, projects, *, lesson_id=None):
    """Read the latest visible revisions in one query, scoped per course.

    Courses with the same class aliases share a SQL predicate. The claim's
    class predicate stays in the outer join so a mismatched claim leaves
    the lesson visible with its initial state.
    """
    if not projects:
        return {}
    projects_by_aliases = {}
    for project in projects:
        aliases = tuple(sorted(expand(project.class_id)))
        if aliases:
            projects_by_aliases.setdefault(aliases, []).append(project.project_id)
    if not projects_by_aliases:
        return {}

    lesson_scopes = []
    claim_scopes = []
    for aliases, project_ids in projects_by_aliases.items():
        in_projects = LessonRow.project_id.in_(project_ids)
        lesson_scopes.append(and_(
            in_projects, LessonRow.class_id.in_(aliases),
            LessonTaskVersionRow.class_id.in_(aliases),
            PublishedTaskRow.class_id.in_(aliases),
        ))
        claim_scopes.append(and_(in_projects, TaskClaimRow.class_id.in_(aliases)))

    statement = (select(LessonRow, LessonTaskVersionRow, PublishedTaskRow, TaskClaimRow,
                        CoursewareRow.lesson_id)
        .outerjoin(CoursewareRow, CoursewareRow.lesson_id == LessonRow.lesson_id)
        .join(LessonTaskVersionRow, LessonTaskVersionRow.lesson_id == LessonRow.lesson_id)
        .join(PublishedTaskRow, PublishedTaskRow.task_version_id == LessonTaskVersionRow.task_version_id)
        .outerjoin(TaskClaimRow, (TaskClaimRow.task_version_id == PublishedTaskRow.task_version_id)
                   & (TaskClaimRow.tenant_id == ctx.tenant_id)
                   & (TaskClaimRow.user_id == ctx.user_id) & or_(*claim_scopes))
        .where(or_(*lesson_scopes), LessonRow.tenant_id == ctx.tenant_id,
               LessonTaskVersionRow.status == "published",
               PublishedTaskRow.tenant_id == ctx.tenant_id,
               or_(PublishedTaskRow.status == "published", PublishedTaskRow.status.is_(None)))
        .order_by(LessonRow.project_id, LessonRow.sequence_no, LessonRow.lesson_id,
                  LessonTaskVersionRow.revision_no.desc()))
    if lesson_id is not None:
        statement = statement.where(LessonRow.lesson_id == lesson_id)

    grouped = {}
    seen = set()
    for lesson, revision, task, claim, deck_id in session.execute(statement):
        if lesson.lesson_id in seen:
            continue
        seen.add(lesson.lesson_id)
        grouped.setdefault(lesson.project_id, []).append(
            _entry(lesson, revision, task, claim, deck_id))
    return grouped


def _course(session, ctx, project, entries=None):
    """单门课程的完整视图（首页摘要与单门详情共用同一形状）。

    entries 由调用方预先批量取好时直接复用（首页路径，避免逐门课再查一次）；
    为 None 时按单门课程入口自己查，/api/student/courses/<id> 与 courseware
    的语义因此保持逐字节不变。
    """
    if entries is None:
        entries = lesson_entries(session, ctx, project)
    return {"project_id": project.project_id, "title": project.title, "course_code": project.course_code,
            "class_id": canonical(project.class_id), "progress": _progress(entries), "lessons": entries}
