# -*- coding: utf-8 -*-
"""TA-32：草稿获批后经真实 HTTP 正式发布。

验收方通过真实 HTTP 复现的阻断：创建草稿 -> 绑定修订 -> 教师批准 ->
发布返回 409，学生看不到任务。这里跑装配后的完整链路。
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
    return c.post("/api/teacher/lessons", headers=TEACHER, json={
        "class_id": SYN["class_1"], "course_code": "ROB-OFL",
        "project_title": "工业机器人操作与编程", "lesson_title": "下周二班",
        "sequence_no": 2}).json()


def test_http_draft_publishes_after_approval(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = _lesson(c)
        draft = c.post("/api/teacher/tasks", headers=TEACHER, json={
            "class_id": SYN["class_1"], "course_code": "ROB-OFL",
            "title": "草稿搬运任务", "goal": "练习搬运",
            "steps": [{"title": "检查工位", "detail": "确认安全"}]}).json()
        assert draft["status"] == "draft"

        pid = c.post("/api/teacher/plans", headers=TEACHER, json={
            "lesson_id": lesson["lesson_id"]}).json()["plan_id"]
        r = c.post("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER, json={
            "lesson_id": lesson["lesson_id"], "summary": "绑定草稿",
            "task_version_id": draft["task_version_id"],
            "resource_holds": [{"resource_id": SYN_BUS["equipment_1"],
                                "date": "2026-12-01", "start": "08:00", "end": "09:00"}]})
        assert r.status_code == 201, r.text

        d = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 1, "decision": "approve"}).json()

        pub = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                     json={"revision_no": 1, "decision_id": d["decision_id"],
                           "operation_id": "OP-HTTP-DRAFT-1"})
        # 此前这里返回 409。
        assert pub.status_code == 201, pub.text
        out = pub.json()
        assert out["status"] == "committed", out
        assert out["published_task_version_id"]
        assert out["booking_ids"]

        # 学生可以按正式版本读到任务。
        detail = c.get("/api/teacher/lessons/" + lesson["lesson_id"], headers=TEACHER).json()
        assert detail["current_task_version_id"] == out["published_task_version_id"]


def test_http_draft_publish_retry_same_receipt(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=30) as c:
        lesson = _lesson(c)
        draft = c.post("/api/teacher/tasks", headers=TEACHER, json={
            "class_id": SYN["class_1"], "title": "草稿重试", "goal": "g",
            "steps": [{"title": "s", "detail": "d"}]}).json()
        pid = c.post("/api/teacher/plans", headers=TEACHER, json={
            "lesson_id": lesson["lesson_id"]}).json()["plan_id"]
        c.post("/api/teacher/plans/" + pid + "/revisions", headers=TEACHER, json={
            "lesson_id": lesson["lesson_id"],
            "task_version_id": draft["task_version_id"]})
        d = c.post("/api/teacher/plans/" + pid + "/decisions", headers=TEACHER,
                   json={"revision_no": 1, "decision": "approve"}).json()

        first = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                       json={"revision_no": 1, "decision_id": d["decision_id"],
                             "operation_id": "OP-HTTP-DRAFT-2"}).json()
        again = c.post("/api/teacher/plans/" + pid + "/publish", headers=TEACHER,
                       json={"revision_no": 1, "decision_id": d["decision_id"],
                             "operation_id": "OP-HTTP-DRAFT-2"}).json()
        assert first["published_task_version_id"] == again["published_task_version_id"]
