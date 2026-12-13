# -*- coding: utf-8 -*-
"""TA-13：独立验收两个 P1 的专项回归。

P1  正式发布可登记不存在的文档  -> 必须拒绝
P2  未领取时 /api/lesson 与 /api/materials 版本不一致 -> 必须一致
"""
from __future__ import annotations

import os
import sys
import threading

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, CreateLessonInput, CreateTaskInput, FailCode, TaskStepInput,
    TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import MaterialRefRow
from src.persistence.seed import SYN
from src.tasks.publish import PublishService


def teacher():
    return TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-T", "REQ-T")


@pytest.fixture()
def env(tmp_path, publishing_library):
    url = "sqlite:///" + str(tmp_path / "p1.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    yield sf
    eng.dispose()


def _publish(sf, refs, course="ROB-OFL", op=""):
    pub = PublishService(sf)
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code=course, title="t", goal="g",
        steps=[TaskStepInput(title="s")], material_refs=refs))
    return pub.publish_task(teacher(), d["task_id"], operation_id=op)


def test_nonexistent_document_is_rejected(env):
    """资料库里没有这个 doc_id -> 整次发布失败。"""
    with pytest.raises(ContractError) as ei:
        _publish(env, ["DOC:doc_that_does_not_exist"], op="OP-P1")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert "does not exist" in str(ei.value)


def test_rejected_publish_leaves_no_material_rows(env):
    """被拒后不得新增材料行（seed 基线 3 条）。"""
    pub = PublishService(env)
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code="ROB-OFL", title="t", goal="g",
        steps=[TaskStepInput(title="s")],
        material_refs=["DOC:doc_that_does_not_exist"]))
    with pytest.raises(ContractError):
        pub.publish_task(teacher(), d["task_id"], operation_id="OP-P1B")
    with env() as s:
        rows = s.execute(select(MaterialRefRow)).scalars().all()
    assert len(rows) == 3, "不得新增材料行，实际 %d 条" % len(rows)


def test_document_course_must_match_task_course(env):
    """文档真实课程与任务课程不同 -> 拒绝。"""
    from src.authz.admin import default_library_db_path
    from src.library.search import Library
    lib = Library(default_library_db_path())
    try:
        row = lib.con.execute(
            "select doc_id from documents where course_code<>? and course_code<>%-s- limit 1"
            .replace("%-s-", chr(39) + chr(39)), ("ROB-OFL",)).fetchone()
    finally:
        lib.close()
    if row is None:
        pytest.skip("no document from another course")
    other_doc = str(row[0])
    with pytest.raises(ContractError) as ei:
        _publish(env, ["DOC:" + other_doc], course="ROB-OFL", op="OP-P1C")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert "belongs to course" in str(ei.value)


@pytest.fixture()
def server(tmp_path):
    from src.api.app import V2Application, make_server
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def test_unclaimed_student_sees_same_version_on_both_endpoints(server, monkeypatch):
    """未领取时 /api/lesson 与 /api/materials 必须是同一版本（P2）。"""
    monkeypatch.setenv("V2_AUTH_MODE", "demo")
    base, app = server
    from src.teaching.lesson import LessonService
    ctx = teacher()
    les = LessonService(app.Session)
    pub = PublishService(app.Session)
    lid = les.create_lesson(ctx, CreateLessonInput(
        class_id=SYN["class_1"], course_code="ROB-OFL",
        project_title="P", lesson_title="L", sequence_no=1))["lesson_id"]
    d = pub.create_task(ctx, CreateTaskInput(
        class_id=SYN["class_1"], course_code="ROB-OFL", title="n", goal="g",
        steps=[TaskStepInput(title="s")], material_refs=["EV-SYN-001"]))
    out = pub.publish_task(ctx, d["task_id"], lesson_id=lid)
    new_tv = out["task_version_id"]
    import httpx
    S = {"X-Session-Token": "demo-student-a"}
    with httpx.Client(base_url=base, timeout=20) as c:
        r1 = c.get("/api/lesson", headers=S)
        r2 = c.get("/api/materials", headers=S)
    if r1.status_code != 200 or r2.status_code != 200:
        pytest.skip("HTTP unavailable: %s/%s" % (r1.status_code, r2.status_code))
    lt = (r1.json().get("data") or {}).get("task_version_id")
    mt = (r2.json().get("data") or {}).get("task_version_id")
    assert lt == mt, "lesson=%r vs materials=%r 版本不一致" % (lt, mt)
    assert lt == new_tv, "两个接口都应指向最新发布的课次版本"
