# -*- coding: utf-8 -*-
"""TA-31：补偿的真实 HTTP 用例。"""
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


def test_http_compensate_releases_booking(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = c.post("/api/teacher/lessons", headers=TEACHER, json={
            "class_id": SYN["class_1"], "course_code": "ROB-OFL",
            "project_title": "工业机器人", "lesson_title": "下周二班",
            "sequence_no": 2}).json()
        pid = c.post("/api/teacher/plans", headers=TEACHER,
                     json={"lesson_id": lesson["lesson_id"]}).json()["plan_id"]
        c.post("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER, json={
            "lesson_id": lesson["lesson_id"],
            "resource_holds": [{"resource_id": SYN_BUS["equipment_1"],
                                "date": "2026-12-01", "start": "08:00",
                                "end": "09:00"}]})
        d = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 1, "decision": "approve"}).json()
        pub = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                     json={"revision_no": 1, "decision_id": d["decision_id"],
                           "operation_id": "OP-HTTP-CMP"}).json()
        assert pub["status"] == "committed"

        # TA-32：只有已撤销的方案才允许补偿。
        c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
               json={"revision_no": 1, "decision": "cancel"})

        r = c.post("/api/teacher/plans/" + pid + "/compensate", headers=TEACHER,
                   json={"operation_id": "OP-HTTP-CMP"})
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["status"] == "compensated"
        assert out["released_booking_ids"] == pub["booking_ids"]


def test_http_compensate_requires_operation_id(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = c.post("/api/teacher/lessons", headers=TEACHER, json={
            "class_id": SYN["class_1"], "course_code": "ROB-OFL",
            "project_title": "工业机器人", "lesson_title": "下周二班",
            "sequence_no": 2}).json()
        pid = c.post("/api/teacher/plans", headers=TEACHER,
                     json={"lesson_id": lesson["lesson_id"]}).json()["plan_id"]
        r = c.post("/api/teacher/plans/" + pid + "/compensate", headers=TEACHER, json={})
        assert r.status_code == 400
        assert r.json()["fail_code"] == "FAIL_SCHEMA"
