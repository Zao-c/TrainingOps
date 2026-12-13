# -*- coding: utf-8 -*-
"""TA-28 / WP03-A：方案修订与教师决定的真实 HTTP 用例。

为什么单独一个文件：单元测试直接调服务，绕过了 HTTP 层。而本轮三条验收
口径都必须在**真实路由 + 真实身份解析 + 真实状态码**上成立：

  * 决定必须显式带 revision_no（不传就 400，绝不默默按最新一版处理）；
  * 预审 / 拒绝 / 取消返回 201 但 committed=false，方案不进 published；
  * 请求体夹带身份字段 -> 400 FAIL_SCHEMA（而不是被当成普通参数）。

本文件不是 PostgreSQL 证据：它用临时 SQLite 文件库与进程内服务器。
"""
from __future__ import annotations

import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.persistence.seed import SYN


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


TEACHER = {"X-Session-Token": "demo-teacher-1"}
STUDENT = {"X-Session-Token": "demo-student-a"}


def _lesson(c):
    r = c.post("/api/teacher/lessons", headers=TEACHER, json={
        "class_id": SYN["class_1"], "course_code": "ROB-OFL",
        "project_title": "工业机器人操作与编程", "lesson_title": "下周二班",
        "sequence_no": 2, "scheduled_at": "2026-12-01T08:00:00+00:00"})
    assert r.status_code == 201, r.text
    return r.json()


def _plan(c, lesson_id):
    r = c.post("/api/teacher/plans", headers=TEACHER, json={
        "lesson_id": lesson_id, "title": "搬运训练安排"})
    assert r.status_code == 201, r.text
    return r.json()


def _revision(c, plan_id, lesson_id, **kw):
    body = {"lesson_id": lesson_id}
    body.update(kw)
    r = c.post("/api/teacher/plans/" + plan_id + "/revisions",
               headers=TEACHER, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_http_plan_decision_binds_to_named_revision(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _lesson(c)
        plan = _plan(c, lesson["lesson_id"])
        pid = plan["plan_id"]

        v1 = _revision(c, pid, lesson["lesson_id"], summary="v1",
                       resource_holds=[{"resource_id": SYN["published_task"],
                                        "date": "2026-12-01",
                                        "start": "08:00", "end": "09:00"}])
        v2 = _revision(c, pid, lesson["lesson_id"], summary="v2")
        assert (v1["revision_no"], v2["revision_no"]) == (1, 2)

        # ---- 预审：不产生正式动作 ----
        r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 1, "decision": "preview"})
        assert r.status_code == 201, r.text
        assert r.json()["committed"] is False

        # ---- 批准 v1 ----
        r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 1, "decision": "approve"})
        assert r.status_code == 201, r.text
        approved = r.json()
        assert approved["revision_no"] == 1
        assert approved["decision"] == "approve"

        # ---- v2 未被旧决定带成批准 ----
        revs = c.get("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER).json()
        status_by_no = {x["revision_no"]: x["status"] for x in revs["revisions"]}
        assert status_by_no[1] == "approved"
        assert status_by_no[2] == "defined"

        # ---- 追加 v3 后旧批准失效，方案退回待批准 ----
        _revision(c, pid, lesson["lesson_id"], summary="v3")
        detail = c.get("/api/teacher/plans/" + pid, headers=TEACHER).json()
        assert detail["status"] == "draft"
        assert detail["approved_revision_no"] == 0
        assert detail["published"] is False

        # ---- 对已被取代的 v1 再批准 -> 400 ----
        r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 1, "decision": "approve"})
        assert r.status_code == 400, r.text
        assert r.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"
        assert r.json()["detail"]["reason_code"] == "revision_not_decidable"


def test_http_preview_reject_cancel_leave_no_public_task(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _lesson(c)
        plan = _plan(c, lesson["lesson_id"])
        pid = plan["plan_id"]
        _revision(c, pid, lesson["lesson_id"], summary="v1")

        for decision in ("preview", "reject", "cancel"):
            r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                       json={"revision_no": 1, "decision": decision})
            assert r.status_code == 201, r.text
            assert r.json()["committed"] is False
            assert r.json()["committed_task_version_id"] == ""

        detail = c.get("/api/teacher/plans/" + pid, headers=TEACHER).json()
        assert detail["published"] is False
        assert detail["published_task_version_id"] == ""

        # 学生端读不到任何东西：本课次既没有正式修订也没有公开任务。
        r = c.get("/api/teacher/lessons/" + lesson["lesson_id"], headers=TEACHER)
        assert r.status_code == 200
        assert r.json()["current_task_version_id"] == ""


def test_http_decision_requires_explicit_revision_no(server):
    """不传 revision_no 必须 400，而不是默默按最新一版落决定。"""
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _lesson(c)
        pid = _plan(c, lesson["lesson_id"])["plan_id"]
        _revision(c, pid, lesson["lesson_id"])

        r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"decision": "approve"})
        assert r.status_code == 400, r.text
        assert r.json()["fail_code"] == "FAIL_SCHEMA"


def test_http_unknown_revision_returns_404_with_known_list(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _lesson(c)
        pid = _plan(c, lesson["lesson_id"])["plan_id"]
        _revision(c, pid, lesson["lesson_id"])
        r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 7, "decision": "approve"})
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["known_revision_nos"] == [1]


def test_http_identity_fields_in_body_are_rejected(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _lesson(c)
        r = c.post("/api/teacher/plans", headers=TEACHER, json={
            "lesson_id": lesson["lesson_id"], "user_id": "U-EVIL"})
        assert r.status_code == 400, r.text
        assert r.json()["fail_code"] == "FAIL_SCHEMA"


def test_http_student_cannot_decide(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _lesson(c)
        pid = _plan(c, lesson["lesson_id"])["plan_id"]
        _revision(c, pid, lesson["lesson_id"])
        r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=STUDENT,
                   json={"revision_no": 1, "decision": "approve"})
        assert r.status_code == 403, r.text
        assert r.json()["fail_code"] == "FAIL_AUTHZ"
