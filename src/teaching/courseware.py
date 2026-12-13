"""Authorized classroom reads and optimistic updates of private reading state."""
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from src.contracts import ContractError, FailCode
from src.persistence.learning_models import CoursewareRow, ReadingRow
from src.persistence.models import LessonRow
from src.teaching.student_learning import require_student_course, lesson_entries

#: 唯一事实来源：项目自制的合成演示课件。该字符串同时被
#: scripts/courseware_demo.py 引用，用来标注它生成的每一份课件的 source 字段。
#: 放在 src 侧是因为"能否外发"属于运行期判定，而 src 不得反向依赖 scripts。
SYNTHETIC_COURSEWARE_SOURCE = "TrainingOps 自制演示课件 · 合成教学资料"

#: 已确认可外发的课件来源 -> 敏感检查结论。目前只有项目自制的合成文本。
#: 教师自编或导自真实教材的课件 source 是自由文本，**默认不在表内**，
#: 因而按"未检查"拒绝出站——这正是 fail-closed 的落点。
_EXTERNAL_SAFE_SOURCES = {SYNTHETIC_COURSEWARE_SOURCE: "SAFE"}


def courseware_sensitive_status(source: str) -> str:
    """课件正文的敏感检查结论（供外发门禁判定，见 src/library/authz.py）。

    为什么不能一律返回 SAFE：课件有两个真实来源——项目自制的合成演示资料，
    以及教师在工作台上传/自编的校本草稿。后者从未做过敏感检查，把它当成
    SAFE 就是把"没人检查过"写成"检查通过"，正是本任务要堵的口子。

    返回 "SAFE" 仅当 source 命中已登记的合成来源；其余一律返回 "未检查"。
    """
    return _EXTERNAL_SAFE_SOURCES.get(str(source or "").strip(), "未检查")


def _classroom(session, ctx, lesson_id):
    project_id = session.scalar(select(LessonRow.project_id).where(
        LessonRow.lesson_id == lesson_id, LessonRow.tenant_id == ctx.tenant_id,
    ))
    if project_id is None:
        raise ContractError(FailCode.FAIL_NOT_FOUND, "lesson not found")
    project = require_student_course(session, ctx, project_id)
    entry = next(iter(lesson_entries(session, ctx, project, lesson_id)), None)
    if entry is None:
        raise ContractError(FailCode.FAIL_NOT_FOUND, "published lesson not found")
    return project, entry, session.get(CoursewareRow, lesson_id)


def _reading(row, count):
    if row is None:
        return {"page": 1, "visited": [], "notes": {}, "revision": 0, "completed": False}
    visited = [page for page in row.visited if 1 <= page <= count]
    return {"page": min(row.page, count), "visited": visited, "notes": row.notes,
            "revision": row.revision, "completed": count > 0 and len(visited) == count}


def _replay_or_conflict(current, page, revision, note):
    # A lost response can be retried once with the original expected revision.
    replay = (current["revision"] == revision + 1 and current["page"] == page
              and (note is None or current["notes"].get(str(page), "") == note))
    return (200 if replay else 409), current


def read_classroom(factory, ctx, lesson_id):
    with factory() as session:
        project, entry, deck = _classroom(session, ctx, lesson_id)
        row = session.get(ReadingRow, (ctx.tenant_id, ctx.user_id, lesson_id))
        pages = deck.pages if deck else []
        return {
            "project": {"project_id": project.project_id, "title": project.title},
            "lesson": entry,
            "pages": pages,
            "materials": deck.materials if deck else [],
            "source": deck.source if deck else None,
            "reading": _reading(row, len(pages)),
        }


def save_reading(factory, ctx, lesson_id, *, page, revision, note=None):
    with factory() as session:
        _, _, deck = _classroom(session, ctx, lesson_id)
        count = len(deck.pages) if deck else 0
        if count == 0:
            raise ContractError(FailCode.FAIL_NOT_FOUND, "courseware not found")
        if page > count:
            raise ContractError(FailCode.FAIL_SCHEMA, "page outside courseware")
        key = (ctx.tenant_id, ctx.user_id, lesson_id)
        row = session.get(ReadingRow, key)
        current = _reading(row, count)
        if current["revision"] != revision:
            return _replay_or_conflict(current, page, revision, note)

        notes = dict(current["notes"])
        if note:
            notes[str(page)] = note
        elif note == "":
            notes.pop(str(page), None)
        # The reader initially displays page 1 even before its first save.
        visited = sorted(set(current["visited"] or [1]) | {page})
        values = dict(page=page, visited=visited, notes=notes, revision=revision + 1,
                      updated_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"))
        if row is None:
            session.add(ReadingRow(tenant_id=key[0], user_id=key[1], lesson_id=lesson_id, **values))
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = session.get(ReadingRow, key)
                if existing is None:
                    raise
                current = _reading(existing, count)
                return _replay_or_conflict(current, page, revision, note)
        else:
            changed = session.execute(update(ReadingRow).where(
                ReadingRow.tenant_id == key[0], ReadingRow.user_id == key[1],
                ReadingRow.lesson_id == lesson_id, ReadingRow.revision == revision,
            ).values(**values))
            if changed.rowcount != 1:
                session.rollback()
                existing = session.get(ReadingRow, key)
                current = _reading(existing, count)
                return _replay_or_conflict(current, page, revision, note)
            session.commit()
        return 200, _reading(ReadingRow(**values), count)
