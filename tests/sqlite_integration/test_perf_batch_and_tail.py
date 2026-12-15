# -*- coding: utf-8 -*-
"""TO-03 / PERF-02 + PERF-03：学生首页批量查询与追踪日志尾部倒序分块读取。

为什么需要这组测试
------------------
改造前，学生首页对**每门**可见课程各调一次 lesson_entries()，于是 1/10/50 门
课程分别打出 3/12/52 条核心 SQL（中位耗时 7.45 -> 218.64 ms）；追踪日志为了
取末 10 条事件，把 5 万行 JSONL（约 11.2 MB）整份读进内存。

这组测试把两条性能约束钉成**可判定的数字**，而不是靠人肉观察：

  * 首页核心 SQL 条数必须与课程数**无关**（1/10/50 门都 <= 5 条），同时返回
    内容与逐门课程入口逐字段一致（跨班隔离、书签、多版本零退化）；
  * 尾部读取的峰值分配 < 1 MiB，且结果与「末 10 条有效事件」精确匹配，
    空文件 / 损坏末行 / 截断末行 / 缺失文件一律降级而不抛错。

SQL 计数用 SQLAlchemy 的 before_cursor_execute 事件，量的是**真实下发到驱动的
语句条数**（而不是 mock 出来的调用次数），因此它同时能发现「悄悄多查一次」的回归。
"""
import json
import tracemalloc
from contextlib import contextmanager

import pytest
from sqlalchemy import event, select

from src.api.state_reader import CurrentState
from src.api.student_learning_routes import dispatch_learning
from src.contracts.identity import TrustedContext
from src.contracts.trace import read_tail_lines
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.learning_models import CoursewareRow, ReadingRow
from src.persistence.models import (
    CourseProjectRow, EnrollmentRow, LessonRow, LessonTaskVersionRow,
    PublishedTaskRow, TaskClaimRow,
)
from src.teaching.student_learning import (
    _batch_lesson_entries, lesson_entries, read_learning,
)

TENANT = "TEN-PERF"
CLASS_VISIBLE = "C1-SYN"
CLASS_HIDDEN = "C2-SYN"
STUDENT = "U-PERF-STUDENT"
TEACHER = "U-PERF-TEACHER"
HOME = "/api/student/learning/home"

#: 首页核心 SQL 的上界（AC 明确要求 <= 5）。
MAX_HOME_SQL = 5
#: 尾部读取的峰值分配上界（AC 明确要求 < 1 MiB）。
MAX_TAIL_PEAK_BYTES = 1024 * 1024


# ---------------------------------------------------------------------------
# 装配：一个只含学习域数据的最小核心库（不依赖 P01 合成种子）
# ---------------------------------------------------------------------------
def _context(class_ids=(CLASS_VISIBLE,)):
    return TrustedContext.from_session(STUDENT, "student", TENANT, list(class_ids),
                                       "TRACE-PERF", "REQ-PERF")


def _add_course(session, index, class_id=CLASS_VISIBLE, courseware=False):
    """一门可见课程：2 个课次，各 1 个已发布任务版本。

    第 1 个课次额外带 revision 2 —— 用来钉住「同一课次只取最新修订」的去重
    语义在批量路径下没有退化。
    """
    project_id = "CP-PERF-%03d" % index
    course_code = "PERF-%03d" % index
    session.add(CourseProjectRow(
        project_id=project_id, class_id=class_id, course_code=course_code,
        title="性能课程 %03d" % index, tenant_id=TENANT, created_by=TEACHER,
        created_at="2026-01-01"))
    for sequence in (1, 2):
        lesson_id = "LS-PERF-%03d-%d" % (index, sequence)
        session.add(LessonRow(
            lesson_id=lesson_id, project_id=project_id, class_id=class_id,
            title="课次 %d" % sequence, sequence_no=sequence, scheduled_at="",
            tenant_id=TENANT, created_by=TEACHER, created_at="2026-01-01"))
        revisions = (1, 2) if sequence == 1 else (1,)
        for revision in revisions:
            version_id = "TV-PERF-%03d-%d-%d" % (index, sequence, revision)
            session.add(PublishedTaskRow(
                task_version_id=version_id,
                published_task_id="PT-PERF-%03d-%d-%d" % (index, sequence, revision),
                class_id=class_id, goal="完成课次 %d" % sequence, steps_json="[]",
                status="published", tenant_id=TENANT,
                title="任务 %d v%d" % (sequence, revision),
                created_at="2026-01-01"))
            session.add(LessonTaskVersionRow(
                revision_id="LR-PERF-%03d-%d-%d" % (index, sequence, revision),
                lesson_id=lesson_id, class_id=class_id, revision_no=revision,
                task_version_id=version_id,
                published_task_id="PT-PERF-%03d-%d-%d" % (index, sequence, revision),
                source_task_id="T-PERF-%03d-%d" % (index, sequence),
                status="published", created_at="2026-01-01"))
    if courseware:
        session.add(CoursewareRow(
            lesson_id="LS-PERF-%03d-1" % index, source="PERF-DECK",
            pages=[{"page": 1, "title": "第一页"}], materials=[]))
    return project_id


def _seed(factory, courses):
    """建 courses 门可见课程 + 1 门跨班（不可见）课程 + 书签。"""
    with factory() as session:
        session.add(EnrollmentRow(user_id=STUDENT, class_id=CLASS_VISIBLE,
                                  role="student", tenant_id=TENANT))
        for index in range(courses):
            # 只给第一门课配课件与书签：首页 resume 必须走 bookmark 分支
            _add_course(session, index, courseware=(index == 0))
        # 跨班课程：学生只登记在 C1-SYN，这门课必须 0 泄露
        _add_course(session, 900, class_id=CLASS_HIDDEN)
        session.add(ReadingRow(
            tenant_id=TENANT, user_id=STUDENT, lesson_id="LS-PERF-000-1",
            page=1, visited=[1], notes={}, revision=1, updated_at="2026-01-02"))
        session.commit()


@pytest.fixture
def factory(tmp_path):
    engine = make_engine("sqlite:///" + (tmp_path / "perf-core.db").as_posix())
    init_db(engine)
    sessions = make_session_factory(engine)
    _seed(sessions, 1)
    try:
        yield engine, sessions
    finally:
        engine.dispose()


@contextmanager
def _count_sql(engine):
    """统计真实下发到驱动的 SQL 条数。"""
    statements = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def _home_sql_count(engine, sessions):
    ctx = _context()
    with _count_sql(engine) as statements:
        payload = read_learning(sessions, ctx)
    return len(statements), payload, statements


# ---------------------------------------------------------------------------
# PERF-02：首页核心 SQL 条数与课程数无关
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("courses", [1, 10, 50])
def test_home_core_sql_is_constant_in_course_count(tmp_path, courses):
    """1 / 10 / 50 门可见课程：核心 SQL 均 <= 5 条（改造前是 3 / 12 / 52）。"""
    engine = make_engine("sqlite:///" + (tmp_path / ("perf-%d.db" % courses)).as_posix())
    init_db(engine)
    sessions = make_session_factory(engine)
    try:
        _seed(sessions, courses)
        count, payload, statements = _home_sql_count(engine, sessions)
        assert count <= MAX_HOME_SQL, (count, statements)
        # 课程数与 SQL 条数必须**解耦**：多一门课不能多一条语句
        assert len(payload["courses"]) == courses
        assert all("lessons" not in course for course in payload["courses"])
    finally:
        engine.dispose()


def test_home_sql_count_does_not_grow_between_1_and_50_courses(tmp_path):
    """直接钉住「不随课程数线性增长」这条性质本身。"""
    engine = make_engine("sqlite:///" + (tmp_path / "perf-growth.db").as_posix())
    init_db(engine)
    sessions = make_session_factory(engine)
    try:
        _seed(sessions, 1)
        baseline, _, _ = _home_sql_count(engine, sessions)
        with sessions() as session:
            for index in range(1, 50):
                _add_course(session, index)
            session.commit()
        grown, payload, statements = _home_sql_count(engine, sessions)
        assert len(payload["courses"]) == 50
        assert grown == baseline, (baseline, grown, statements)
        assert grown <= MAX_HOME_SQL
    finally:
        engine.dispose()


def test_home_matches_per_course_entry_field_by_field(factory):
    """批量结果必须与逐门课程入口逐字段一致（这是向后兼容的硬证据）。"""
    engine, sessions = factory
    ctx = _context()
    home = read_learning(sessions, ctx)
    assert home["class_ids"] == [CLASS_VISIBLE]
    with sessions() as session:
        projects = list(session.scalars(select(CourseProjectRow).where(
            CourseProjectRow.tenant_id == TENANT,
            CourseProjectRow.class_id == CLASS_VISIBLE)))
        grouped = _batch_lesson_entries(session, ctx, projects)
        for project in projects:
            # 批量路径 vs 单门路径：课次行必须完全相同（顺序、字段、去重）
            assert grouped[project.project_id] == lesson_entries(session, ctx, project)
    for summary in home["courses"]:
        detail = read_learning(sessions, ctx, summary["project_id"])
        assert {key: value for key, value in detail.items() if key != "lessons"} == summary
    # 首页 summary 的字段集合是既有前端契约，不允许增删
    assert set(home["courses"][0]) == {"project_id", "title", "course_code",
                                       "class_id", "progress"}
    assert set(home) == {"class_ids", "courses", "resume", "progress"}


def test_home_keeps_bookmark_resume_and_latest_revision(factory):
    """书签定位、多版本取最新、进度聚合三条既有语义零退化。"""
    engine, sessions = factory
    home = read_learning(sessions, _context())
    # 书签指向 LS-PERF-000-1，且该课次有课件 -> resume 走 courseware 分支
    assert home["resume"] == {
        "project_id": "CP-PERF-000", "course_title": "性能课程 000",
        "lesson_id": "LS-PERF-000-1", "lesson_title": "课次 1",
        "kind": "courseware", "page": 1,
    }
    # 1 门课 x 2 个课次 = 2 条任务状态（首页 progress 是**全量**聚合）
    assert home["progress"] == {"total": 2, "submitted": 0, "claimed": 0}
    detail = read_learning(sessions, _context(), "CP-PERF-000")
    lessons = detail["lessons"]
    assert [lesson["lesson_id"] for lesson in lessons] == [
        "LS-PERF-000-1", "LS-PERF-000-2"]
    # revision 2 已发布，必须取最新修订而不是 rev1
    assert [lesson["task"]["revision"] for lesson in lessons] == [2, 1]
    assert lessons[0]["has_courseware"] is True
    assert lessons[1]["has_courseware"] is False


def test_home_never_leaks_cross_class_course(factory):
    """跨班未授权课程 0 泄露（AC 明确要求）。"""
    engine, sessions = factory
    home = read_learning(sessions, _context())
    assert [course["project_id"] for course in home["courses"]] == ["CP-PERF-000"]
    assert all(course["class_id"] == CLASS_VISIBLE for course in home["courses"])
    # 跨班课程既不在列表里，也不能被单门入口读到（403 而非 404 之外的成功）
    with pytest.raises(Exception) as excinfo:
        read_learning(sessions, _context(), "CP-PERF-900")
    assert "FAIL_AUTHZ" in str(excinfo.value) or "outside student scope" in str(excinfo.value)


def test_home_route_payload_is_unchanged(factory):
    """HTTP 层返回结构不变：{ok, class_ids, courses, resume, progress}。"""
    engine, sessions = factory
    status, payload = dispatch_learning("GET", HOME, sessions, _context(), {})
    assert status == 200 and payload["ok"] is True
    assert set(payload) == {"ok", "class_ids", "courses", "resume", "progress"}
    assert payload["class_ids"] == [CLASS_VISIBLE]
    assert payload["progress"] == {"total": 2, "submitted": 0, "claimed": 0}
    status, courses = dispatch_learning("GET", "/api/student/courses", sessions,
                                       _context(), {})
    assert status == 200 and courses["ok"] is True
    assert [c["project_id"] for c in courses["courses"]] == ["CP-PERF-000"]
    status, detail = dispatch_learning("GET", "/api/student/courses/CP-PERF-000",
                                      sessions, _context(), {})
    assert status == 200 and len(detail["course"]["lessons"]) == 2


# ---------------------------------------------------------------------------
# PERF-03：追踪日志尾部倒序分块读取
# ---------------------------------------------------------------------------
def _write_jsonl(path, rows):
    with open(str(path), "w", encoding="utf-8", newline="") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _events(total):
    return [{"trace_id": "TRC-%06d" % index, "node_name": "step_%d" % index,
             "duration_ms": index} for index in range(total)]


@pytest.mark.parametrize("total", [100, 10000, 50000])
def test_tail_read_matches_last_events_within_memory_bound(tmp_path, total):
    """100 / 1 万 / 5 万行：末 10 条精确匹配，峰值分配 < 1 MiB。"""
    path = tmp_path / ("trace-%d.jsonl" % total)
    rows = _events(total)
    _write_jsonl(path, rows)
    # 预热：让 json 解码器的一次性分配落在测量窗口之外
    assert read_tail_lines(str(path), 10) == rows[-10:]
    tracemalloc.start()
    try:
        result = read_tail_lines(str(path), 10)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == rows[-10:], (len(result), result[:1])
    assert peak < MAX_TAIL_PEAK_BYTES, (total, peak)


def test_tail_read_handles_empty_and_missing_file(tmp_path):
    """空文件 / 不存在的文件 -> []，绝不抛错（读日志不能把页面打成 500）。"""
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    assert read_tail_lines(str(empty), 10) == []
    assert read_tail_lines(str(tmp_path / "missing.jsonl"), 10) == []


def test_tail_read_skips_corrupt_and_truncated_tail(tmp_path):
    """损坏末行 / 无换行截断末行 / 空行：跳过该行继续往前取，不抛错。"""
    path = tmp_path / "corrupt.jsonl"
    rows = _events(20)
    _write_jsonl(path, rows)
    with open(str(path), "a", encoding="utf-8", newline="") as handle:
        handle.write("{\"trace_id\": \"BROKEN\"\n")          # 损坏 JSON
        handle.write("\n")                                    # 空行
        handle.write("{\"trace_id\": \"TRUNCATED\"")         # 末行无换行、被截断
    assert read_tail_lines(str(path), 10) == rows[-10:]


def test_tail_read_returns_all_rows_when_fewer_than_limit(tmp_path):
    """不足 limit 行时返回全部有效行（与 readlines()[-limit:] 语义一致）。"""
    path = tmp_path / "short.jsonl"
    rows = _events(3)
    _write_jsonl(path, rows)
    assert read_tail_lines(str(path), 10) == rows
    assert read_tail_lines(str(path), 1) == rows[-1:]


def test_tail_read_survives_multibyte_utf8(tmp_path):
    """中文内容跨块边界时不能被切断成坏行。"""
    path = tmp_path / "utf8.jsonl"
    rows = [{"trace_id": "TRC-UTF8-%03d" % index,
             "node_name": "检索与生成步骤 %03d" % index} for index in range(500)]
    _write_jsonl(path, rows)
    assert read_tail_lines(str(path), 10) == rows[-10:]
    assert read_tail_lines(str(path), 10, chunk_size=7) == rows[-10:]


def test_recent_trace_uses_tail_reader_and_keeps_clamp(tmp_path):
    """CurrentState.recent_trace 走尾部读取，limit 钳制语义保持不变。"""
    path = tmp_path / "state-trace.jsonl"
    rows = _events(50)
    _write_jsonl(path, rows)
    state = CurrentState(session_factory=None, trace_sink=None, trace_path=str(path),
                         demo_sessions={}, extended=None, json_response=None)
    assert state.recent_trace(10) == rows[-10:]
    assert len(state.recent_trace(0)) == 1          # 下限钳到 1
    assert len(state.recent_trace(10 ** 6)) == 50   # 上限钳到 100，文件只有 50 行
    assert state.recent_trace(-5) == rows[-1:]      # 负数同样钳到 1


def test_recent_trace_peak_memory_is_bounded_on_50k_lines(tmp_path):
    """端到端：5 万行日志走 recent_trace 的峰值分配仍 < 1 MiB。"""
    path = tmp_path / "big-trace.jsonl"
    rows = _events(50000)
    _write_jsonl(path, rows)
    state = CurrentState(session_factory=None, trace_sink=None, trace_path=str(path),
                         demo_sessions={}, extended=None, json_response=None)
    assert state.recent_trace(10) == rows[-10:]     # 预热
    tracemalloc.start()
    try:
        result = state.recent_trace(10)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == rows[-10:]
    assert peak < MAX_TAIL_PEAK_BYTES, peak
    # 缺失文件同样降级为空列表
    missing = CurrentState(session_factory=None, trace_sink=None,
                           trace_path=str(tmp_path / "nope.jsonl"),
                           demo_sessions={}, extended=None, json_response=None)
    assert missing.recent_trace(10) == []


@pytest.mark.parametrize("foreign_row", ["lesson", "revision", "task", "claim"])
def test_shared_lesson_query_preserves_per_course_scope(factory, foreign_row):
    engine, sessions = factory
    ctx = _context((CLASS_VISIBLE, CLASS_HIDDEN))
    with sessions() as session:
        session.add(EnrollmentRow(user_id=STUDENT, class_id=CLASS_HIDDEN,
                                  role="student", tenant_id=TENANT))
        project = session.scalar(select(CourseProjectRow).where(
            CourseProjectRow.project_id == "CP-PERF-000"))
        project.class_id = "CLASS-SYN-BUS-1"
        lesson = session.scalar(select(LessonRow).where(
            LessonRow.lesson_id == "LS-PERF-000-1"))
        revision = session.scalar(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.task_version_id == "TV-PERF-000-1-2"))
        task = session.scalar(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == "TV-PERF-000-1-2"))
        claim = TaskClaimRow(
            claim_id="CLAIM-PERF-SCOPE", operation_id="OP-PERF-SCOPE",
            user_id=STUDENT, tenant_id=TENANT, class_id=CLASS_VISIBLE,
            task_version_id=task.task_version_id, published_task_id=task.published_task_id,
            training_run_id="RUN-PERF-SCOPE", status="claimed", claimed_at="2026-01-03")
        session.add(claim)
        {"lesson": lesson, "revision": revision, "task": task, "claim": claim}[foreign_row].class_id = CLASS_HIDDEN
        session.commit()

    with sessions() as session:
        projects = list(session.scalars(select(CourseProjectRow).where(
            CourseProjectRow.tenant_id == TENANT)))
        with _count_sql(engine) as statements:
            grouped = _batch_lesson_entries(session, ctx, projects)
        assert len(statements) == 1
        assert len(grouped["CP-PERF-900"]) == 2
        project = next(p for p in projects if p.project_id == "CP-PERF-000")
        entries = grouped[project.project_id]
        assert entries == lesson_entries(session, ctx, project)
        filtered = lesson_entries(session, ctx, project, "LS-PERF-000-1")
        if foreign_row == "lesson":
            assert [e["lesson_id"] for e in entries] == ["LS-PERF-000-2"]
            assert filtered == []
        else:
            assert len(entries) == 2 and filtered == entries[:1]
            assert entries[0]["task"]["state"] == "not_started"
            assert entries[0]["task"]["revision"] == (2 if foreign_row == "claim" else 1)

    home = read_learning(sessions, ctx)
    assert len(home["courses"]) == 2
    for summary in home["courses"]:
        detail = read_learning(sessions, ctx, summary["project_id"])
        assert summary["progress"] == detail["progress"]
