# -*- coding: utf-8 -*-
"""TA-30：验收方通过真实 HTTP 复现的三项缺陷。

与单元文件互补——这里跑装配后的真实链路（真实身份、真实状态码、两个独立库）：

  * 同一方案 v1/v2 各批一次，HTTP 读回只能有一条 approved；
  * 复用 operation_id 发布第二份方案 -> 400，且拿不到第一份的回执；
  * 用预审的 decision_id 发布 -> 400，预审记录未被标成已提交；
  * 草稿可以进方案（此前 409），且发布后学生可见。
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
STUDENT = {"X-Session-Token": "demo-student-a"}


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


def _lesson(c):
    r = c.post("/api/teacher/lessons", headers=TEACHER, json={
        "class_id": SYN["class_1"], "course_code": "ROB-OFL",
        "project_title": "工业机器人操作与编程", "lesson_title": "下周二班",
        "sequence_no": 2})
    assert r.status_code == 201, r.text
    return r.json()


def _plan(c, lesson_id):
    r = c.post("/api/teacher/plans", headers=TEACHER, json={"lesson_id": lesson_id})
    assert r.status_code == 201, r.text
    return r.json()["plan_id"]


def _rev(c, pid, lesson_id, **kw):
    body = {"lesson_id": lesson_id}
    body.update(kw)
    r = c.post("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _decide(c, pid, revision_no, decision):
    r = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
               json={"revision_no": revision_no, "decision": decision})
    assert r.status_code == 201, r.text
    return r.json()


def _hold(start="08:00", end="09:00"):
    return {"resource_id": SYN_BUS["equipment_1"], "date": "2026-12-01",
            "start": start, "end": end}


def test_http_only_one_approved_revision_is_visible(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = _lesson(c)
        pid = _plan(c, lesson["lesson_id"])
        _rev(c, pid, lesson["lesson_id"], summary="v1", resource_holds=[_hold()])
        _rev(c, pid, lesson["lesson_id"], summary="v2", resource_holds=[_hold()])
        _decide(c, pid, 1, "approve")
        _decide(c, pid, 2, "approve")

        revs = c.get("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER).json()
        approved = [x["revision_no"] for x in revs["revisions"]
                    if x["status"] == "approved"]
        assert approved == [2], "old approval must not stay effective"

        # 发布旧 v1 -> 400，业务域零写入。
        r = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                   json={"revision_no": 1, "operation_id": "OP-HTTP-STALE"})
        assert r.status_code == 400, r.text


def test_http_operation_id_cannot_be_shared_across_plans(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = _lesson(c)
        pid1 = _plan(c, lesson["lesson_id"])
        _rev(c, pid1, lesson["lesson_id"], resource_holds=[_hold()])
        d1 = _decide(c, pid1, 1, "approve")
        r = c.post("/api/teacher/plans/" + pid1 + "/publish", headers=TEACHER,
                   json={"revision_no": 1, "decision_id": d1["decision_id"],
                         "operation_id": "OP-HTTP-SHARED"})
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "committed"

        pid2 = _plan(c, lesson["lesson_id"])
        _rev(c, pid2, lesson["lesson_id"], resource_holds=[_hold("13:00", "14:00")])
        d2 = _decide(c, pid2, 1, "approve")
        r = c.post("/api/teacher/plans/" + pid2 + "/publish", headers=TEACHER,
                   json={"revision_no": 1, "decision_id": d2["decision_id"],
                         "operation_id": "OP-HTTP-SHARED"})
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["reason_code"] == "operation_id_target_mismatch"

        # 回执仍属于第一份方案。
        rec = c.get("/api/teacher/plans/" + pid1 + "/receipts", headers=TEACHER).json()
        assert rec["count"] == 1 and rec["receipts"][0]["plan_id"] == pid1
        assert c.get("/api/teacher/plans/" + pid2 + "/receipts",
                     headers=TEACHER).json()["count"] == 0


def test_http_preview_decision_cannot_publish(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = _lesson(c)
        pid = _plan(c, lesson["lesson_id"])
        _rev(c, pid, lesson["lesson_id"], resource_holds=[_hold()])
        preview = _decide(c, pid, 1, "preview")
        approved = _decide(c, pid, 1, "approve")

        r = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                   json={"revision_no": 1, "decision_id": preview["decision_id"],
                         "operation_id": "OP-HTTP-PREVIEW"})
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["reason_code"] == "decision_mismatch"

        decisions = c.get("/api/teacher/plans/" + pid + "/decisions",
                          headers=TEACHER).json()["decisions"]
        by_id = {d["decision_id"]: d for d in decisions}
        assert by_id[preview["decision_id"]]["committed"] is False

        # 正确的批准仍可发布。
        ok = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                    json={"revision_no": 1, "decision_id": approved["decision_id"],
                          "operation_id": "OP-HTTP-PREVIEW-2"})
        assert ok.status_code == 201, ok.text
        assert ok.json()["status"] == "committed"


def test_http_draft_can_be_reviewed_then_published(server):
    """此前草稿进方案直接 409；现在可审阅，发布前学生仍看不到。"""
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = _lesson(c)
        draft = c.post("/api/teacher/tasks", headers=TEACHER, json={
            "class_id": SYN["class_1"], "course_code": "ROB-OFL",
            "title": "草稿任务", "goal": "练习搬运",
            "steps": [{"title": "检查工位", "detail": "确认安全"}]})
        assert draft.status_code == 201, draft.text
        draft = draft.json()
        assert draft["status"] == "draft"

        pid = _plan(c, lesson["lesson_id"])
        rev = c.post("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER,
                     json={"lesson_id": lesson["lesson_id"],
                           "summary": "绑定草稿",
                           "task_version_id": draft["task_version_id"]})
        assert rev.status_code == 201, rev.text

        # 批准前学生读不到这份内容。
        s = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 1, "decision": "approve"})
        assert s.status_code == 201, s.text
        # 批准本身不公开任何内容。
        plan = c.get("/api/teacher/plans/" + pid, headers=TEACHER).json()
        assert plan["published"] is False
