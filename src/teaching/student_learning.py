"""Learner course and current task projections from the teaching domain."""
import json

from sqlalchemy import or_, select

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
    aliases = expand(project.class_id)
    statement = (select(LessonRow, LessonTaskVersionRow, PublishedTaskRow, TaskClaimRow,
                        CoursewareRow.lesson_id)
        .outerjoin(CoursewareRow, CoursewareRow.lesson_id == LessonRow.lesson_id)
        .join(LessonTaskVersionRow, LessonTaskVersionRow.lesson_id == LessonRow.lesson_id)
        .join(PublishedTaskRow, PublishedTaskRow.task_version_id == LessonTaskVersionRow.task_version_id)
        .outerjoin(TaskClaimRow, (TaskClaimRow.task_version_id == PublishedTaskRow.task_version_id)
                   & (TaskClaimRow.tenant_id == ctx.tenant_id)
                   & (TaskClaimRow.user_id == ctx.user_id) & TaskClaimRow.class_id.in_(aliases))
        .where(LessonRow.project_id == project.project_id, LessonRow.tenant_id == ctx.tenant_id,
               LessonRow.class_id.in_(aliases), LessonTaskVersionRow.class_id.in_(aliases),
               LessonTaskVersionRow.status == "published", PublishedTaskRow.class_id.in_(aliases),
               PublishedTaskRow.tenant_id == ctx.tenant_id,
               or_(PublishedTaskRow.status == "published", PublishedTaskRow.status.is_(None)))
        .order_by(LessonRow.sequence_no, LessonRow.lesson_id, LessonTaskVersionRow.revision_no.desc()))
    if lesson_id is not None:
        statement = statement.where(LessonRow.lesson_id == lesson_id)
    visible = {}
    for lesson, revision, task, claim, deck_id in session.execute(statement):
        if lesson.lesson_id in visible:
            continue
        visible[lesson.lesson_id] = _entry(lesson, revision, task, claim, deck_id)
    return list(visible.values())


def _entry(lesson, revision, task, claim, deck_id):
    """课次摘要的**唯一**组装点。

    单门课程路径（lesson_entries）与首页批量路径（_batch_lesson_entries）共用它，
    避免两份逐字段拷贝各自漂移 —— 首页返回结构与单门详情必须永远一致。
    """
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


def _batch_lesson_entries(session, ctx, projects):
    """一次 IN (...) 批量取回多门课程的课次摘要（TO-03 / PERF-02）。

    改造前首页对每门可见课程各调一次 _course() -> lesson_entries()，于是 1/10/50
    门课程分别打出 3/12/52 条 SQL（班级 1 条 + 课程列表 1 条 + 每门课 1 条），
    中位耗时 7.45 -> 218.64 ms。首页其实只需要「每门课有几节课、各自什么状态」
    这类摘要，逐门课重复查同一批表是纯粹的浪费。

    这里的做法：把「可见项目」当成一个集合，用一条带 project_id IN (...) 的查询
    取回全部课次行，再在内存里按 project_id 分组组装。

    为什么还要在 Python 里再过一遍班级别名
    ----------------------------------------
    单门课程版本用 expand(project.class_id) 作为**该门课**的别名集合；批量版只能
    把各门课的别名取并集放进 IN (...)，那是个**超集**。为了与单门语义逐行等价
    （不能因为另一门课的别名让本门课多看到一行），这里对每一行再按它所属项目的
    别名集合判定一次。别名只映射到同一个班，因此不扩大权限。

    排序仍是 (sequence_no, lesson_id, revision_no DESC)，与单门版本一致；
    「同一课次只取第一条」的去重规则也一致（revision_no 降序，即取最新修订）。
    """
    if not projects:
        return {}
    aliases_by_project = {p.project_id: set(expand(p.class_id)) for p in projects}
    all_aliases = sorted({alias for names in aliases_by_project.values() for alias in names})
    statement = (select(LessonRow, LessonTaskVersionRow, PublishedTaskRow, TaskClaimRow,
                        CoursewareRow.lesson_id)
        .outerjoin(CoursewareRow, CoursewareRow.lesson_id == LessonRow.lesson_id)
        .join(LessonTaskVersionRow, LessonTaskVersionRow.lesson_id == LessonRow.lesson_id)
        .join(PublishedTaskRow, PublishedTaskRow.task_version_id == LessonTaskVersionRow.task_version_id)
        .outerjoin(TaskClaimRow, (TaskClaimRow.task_version_id == PublishedTaskRow.task_version_id)
                   & (TaskClaimRow.tenant_id == ctx.tenant_id)
                   & (TaskClaimRow.user_id == ctx.user_id) & TaskClaimRow.class_id.in_(all_aliases))
        .where(LessonRow.project_id.in_([p.project_id for p in projects]),
               LessonRow.tenant_id == ctx.tenant_id,
               LessonRow.class_id.in_(all_aliases),
               LessonTaskVersionRow.class_id.in_(all_aliases),
               LessonTaskVersionRow.status == "published", PublishedTaskRow.class_id.in_(all_aliases),
               PublishedTaskRow.tenant_id == ctx.tenant_id,
               or_(PublishedTaskRow.status == "published", PublishedTaskRow.status.is_(None)))
        .order_by(LessonRow.project_id, LessonRow.sequence_no, LessonRow.lesson_id,
                  LessonTaskVersionRow.revision_no.desc()))
    grouped = {}
    seen = {}
    for lesson, revision, task, claim, deck_id in session.execute(statement):
        names = aliases_by_project.get(lesson.project_id)
        if names is None:
            continue
        if (lesson.class_id not in names or revision.class_id not in names
                or task.class_id not in names):
            continue
        if claim is not None and claim.class_id not in names:
            claim = None
        visited = seen.setdefault(lesson.project_id, set())
        if lesson.lesson_id in visited:
            continue
        visited.add(lesson.lesson_id)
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
