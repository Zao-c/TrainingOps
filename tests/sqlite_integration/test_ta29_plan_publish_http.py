# -*- coding: utf-8 -*-
"""TA-29 / WP03-B：跨域发布与对账的真实 HTTP 用例。

与单元文件互补：这里跑的是**装配后的真实链路**——app 注入 coordinator、
真实身份解析、真实状态码，以及 core/business 两个独立库。

覆盖：
  * 批准 -> 发布 -> 回执 committed，且业务域真的有那笔预约；
  * 不带 revision_no 发布 -> 400（不接受"方案当前版本"这种隐含目标）；
  * 预审/拒绝/取消之后发布 -> 400，零写入；
  * 回执列表可读，教师能对账。
"""
from __future__ import annotations

import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import SYN_BUS
from src.persistence.seed import SYN

TEACHER = {"X-Session-Token": "demo-teacher-1"}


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


def _setup_plan(c, with_holds=True):
    r = c.post("/api/teacher/lessons", headers=TEACHER, json={
        "class_id": SYN["class_1"], "course_code": "ROB-OFL",
        "project_title": "工业机器人操作与编程", "lesson_title": "下周二班",
        "sequence_no": 2})
    assert r.status_code == 201, r.text
    lesson = r.json()
    pid = c.post("/api/teacher/plans", headers=TEACHER, json={
        "lesson_id": lesson["lesson_id"], "title": "搬运训练安排"}).json()["plan_id"]
    holds = []
    if with_holds:
        holds = [{"resource_id": SYN_BUS["equipment_1"], "date": "2026-12-01",
                  "start": "08:00", "end": "09:00"}]
    rev = c.post("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER, json={
        "lesson_id": lesson["lesson_id"], "summary": "v1",
        "resource_holds": holds})
    assert rev.status_code == 201, rev.text
    return pid, lesson


def test_http_publish_commits_and_is_readable(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        pid, _lesson = _setup_plan(c)
        decision = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                          json={"revision_no": 1, "decision": "approve"})
        assert decision.status_code == 201, decision.text
        did = decision.json()["decision_id"]

        r = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                   json={"revision_no": 1, "decision_id": did,
                         "operation_id": "OP-HTTP-1"})
        assert r.status_code == 201, r.text
        receipt = r.json()
        assert receipt["status"] == "committed"
        assert receipt["booking_ids"], "business domain must be read back"

        # 回执可读回，且对账不会改变已完成的结论。
        lst = c.get("/api/teacher/plans/" + pid + "/receipts", headers=TEACHER)
        assert lst.status_code == 200
        assert lst.json()["count"] == 1
        rec = c.post("/api/teacher/plans/" + pid + "/reconcile", headers=TEACHER,
                     json={"operation_id": "OP-HTTP-1"})
        assert rec.status_code == 200
        assert rec.json()["status"] == "committed"

        # 方案已被标记为已发布。
        plan = c.get("/api/teacher/plans/" + pid, headers=TEACHER).json()
        assert plan["published"] is True


def test_http_publish_requires_revision_no(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        pid, _lesson = _setup_plan(c)
        c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
               json={"revision_no": 1, "decision": "approve"})
        r = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                   json={"operation_id": "OP-HTTP-2"})
        assert r.status_code == 400, r.text
        assert r.json()["fail_code"] == "FAIL_SCHEMA"


def test_http_publish_after_reject_writes_nothing(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        pid, _lesson = _setup_plan(c)
        c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
               json={"revision_no": 1, "decision": "reject"})
        r = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                   json={"revision_no": 1, "operation_id": "OP-HTTP-3"})
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["reason_code"] == "revision_not_approved"

        lst = c.get("/api/teacher/plans/" + pid + "/receipts", headers=TEACHER)
        assert lst.json()["count"] == 0, "a refused publish must leave no receipt"
        plan = c.get("/api/teacher/plans/" + pid, headers=TEACHER).json()
        assert plan["published"] is False


def test_http_receipt_action_must_match_plan_path(server):
    import httpx
    base, _ = server
    with httpx.Client(base_url=base, timeout=30) as client:
        plan_id, lesson = _setup_plan(client)
        other_plan = client.post("/api/teacher/plans", headers=TEACHER,
                                 json={"lesson_id": lesson["lesson_id"]})
        assert other_plan.status_code == 201
        other_plan_id = other_plan.json()["plan_id"]
        assert other_plan_id != plan_id
        prefix = "/api/teacher/plans/" + plan_id
        decision = client.post(prefix + "/decisions", headers=TEACHER,
                               json={"revision_no": 1, "decision": "approve"})
        assert decision.status_code == 201
        operation_id = "OP-PATH-SCOPE"
        published = client.post(prefix + "/publish", headers=TEACHER, json={
            "revision_no": 1, "decision_id": decision.json()["decision_id"],
            "operation_id": operation_id,
        })
        assert published.status_code == 201
        assert published.json()["status"] == "committed"
        cancelled = client.post(prefix + "/decisions", headers=TEACHER,
                                json={"revision_no": 1, "decision": "cancel"})
        assert cancelled.status_code == 201

        for action in ("reconcile", "compensate"):
            response = client.post(
                "/api/teacher/plans/" + other_plan_id + "/" + action,
                headers=TEACHER, json={"operation_id": operation_id})
            assert response.status_code == 404
            assert response.json()["fail_code"] == "FAIL_NOT_FOUND"

        receipts = client.get(prefix + "/receipts", headers=TEACHER)
        assert receipts.status_code == 200
        assert receipts.json()["receipts"][0]["status"] == "committed"
        compensated = client.post(prefix + "/compensate", headers=TEACHER,
                                  json={"operation_id": operation_id})
        assert compensated.status_code == 200
        assert compensated.json()["status"] == "compensated"
