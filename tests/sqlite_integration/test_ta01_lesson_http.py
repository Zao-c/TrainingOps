# -*- coding: utf-8 -*-
"""TA-01 / WP01-A：课次与正式版本的真实 HTTP 端到端用例。

为什么单独一个文件
------------------
单元测试直接调服务，绕过了 HTTP 层；而"学生只可读取本班已发布版本"这条验收
规则必须在**真实路由 + 真实身份解析 + 真实状态码**上成立。本文件用
make_server + X-Session-Token 跑完整链路，不使用任何 mock。

覆盖
----
  * 教师建课次 -> 建草稿 -> 发布 v1（同一事务登记修订）-> 本班学生立即可见；
  * 学生领取 v1 -> 教师发 v2 -> 学生默认路径看到 v2，但领取记录仍指向 v1；
  * 草稿在任何阶段都不出现在学生端；
  * 跨班教师读取/发布该课次 -> 403 FAIL_AUTHZ；
  * 不存在的课次 -> 404 FAIL_NOT_FOUND；
  * 请求体夹带身份字段 -> 400 FAIL_SCHEMA。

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


def _new_task(c, title, goal):
    r = c.post("/api/teacher/tasks", headers=TEACHER, json={
        "class_id": SYN["class_1"], "course_code": "ROB-OFL",
        "title": title, "goal": goal,
        "steps": [{"title": "检查工位", "detail": "确认安全防护"}],
        "requirements": "提交运行记录", "deadline": "2026-12-31"})
    assert r.status_code == 201, r.text
    return r.json()


def _new_lesson(c, title="下周二班：搬运训练"):
    r = c.post("/api/teacher/lessons", headers=TEACHER, json={
        "class_id": SYN["class_1"], "course_code": "ROB-OFL",
        "project_title": "工业机器人操作与编程", "lesson_title": title,
        "sequence_no": 2, "scheduled_at": "2026-12-01T08:00:00+00:00"})
    assert r.status_code == 201, r.text
    return r.json()


def test_http_lesson_v1_then_v2_keeps_old_claim(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _new_lesson(c)
        lid = lesson["lesson_id"]
        assert lesson["current_task_version_id"] == ""

        # ---- v1：建草稿 -> 发布进课次 ----
        t1 = _new_task(c, "搬运训练 v1", "完成搬运训练")
        r = c.post("/api/teacher/lessons/" + lid + "/publish", headers=TEACHER,
                   json={"task_id": t1["task_id"]})
        assert r.status_code == 201, r.text
        v1 = r.json()
        assert v1["revision_no"] == 1

        # 本班学生立即看到 v1
        r = c.get("/api/lesson", headers=STUDENT)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["task_version_id"] == v1["task_version_id"]

        # 学生在 v1 上真实领取
        r = c.post("/api/student/tasks/" + v1["task_version_id"] + "/claim",
                   headers=STUDENT, json={})
        assert r.status_code == 201, r.text
        claim = r.json()
        assert claim["task_version_id"] == v1["task_version_id"]

        # ---- v2：同课次再发一版（新任务行，绝不改写 v1）----
        t2 = _new_task(c, "搬运训练 v2", "完成搬运训练（含异常处置）")
        r = c.post("/api/teacher/lessons/" + lid + "/publish", headers=TEACHER,
                   json={"task_id": t2["task_id"]})
        assert r.status_code == 201, r.text
        v2 = r.json()
        assert v2["revision_no"] == 2
        assert v2["task_version_id"] != v1["task_version_id"]

        # 学生默认路径看到 v2
        r = c.get("/api/lesson", headers=STUDENT)
        assert r.json()["data"]["task_version_id"] == v2["task_version_id"]

        # 旧领取仍指向 v1：读 v1 的进度必须仍然可用（不因改版而断链）
        r = c.get("/api/student/tasks/" + v1["task_version_id"] + "/progress",
                  headers=STUDENT)
        assert r.status_code == 200, r.text
        assert r.json()["task_version_id"] == v1["task_version_id"]
        assert r.json()["training_run_id"] == claim["training_run_id"]

        # 教师能独立回读 v1 与 v2 两条修订
        r = c.get("/api/teacher/lessons/" + lid + "/revisions", headers=TEACHER)
        assert r.status_code == 200, r.text
        revs = {x["revision_no"]: x for x in r.json()["revisions"]}
        assert set(revs) == {1, 2}
        assert revs[1]["task_version_id"] == v1["task_version_id"]
        assert revs[1]["status"] == "superseded"
        assert revs[2]["status"] == "published"

        # 课次详情：当前生效版本是 v2
        r = c.get("/api/teacher/lessons/" + lid, headers=TEACHER)
        assert r.status_code == 200, r.text
        detail = r.json()
        assert detail["current_revision_no"] == 2
        assert detail["revision_nos"] == [1, 2]


def test_http_draft_never_reaches_student(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _new_lesson(c)
        draft = _new_task(c, "外泄检查草稿", "绝不该被学生看到")

        # 学生端仍是种子里那条历史任务，绝不是这条草稿
        r = c.get("/api/lesson", headers=STUDENT)
        assert r.json()["data"]["task_version_id"] != draft["task_version_id"]

        # 学生任务列表里也没有它
        r = c.get("/api/student/tasks", headers=STUDENT)
        assert r.status_code == 200, r.text
        ids = {t["task_version_id"] for t in r.json()["tasks"]}
        assert draft["task_version_id"] not in ids

        # 课次上也没有任何修订
        r = c.get("/api/teacher/lessons/" + lesson["lesson_id"], headers=TEACHER)
        assert r.json()["revision_nos"] == []


def test_http_cross_class_lesson_access_is_403(server):
    import httpx
    from src.api import app as appmod
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        lesson = _new_lesson(c)
        appmod.DEMO_SESSIONS["demo-teacher-c2"] = {
            "user_id": "U-SYN-T2", "role": "teacher",
            "class_scope_ids": [SYN["class_2"]],
            "training_run_id": "", "task_version_id": SYN["task_version"],
            "label": "C2 教师（测试注入）"}
        try:
            C2 = {"X-Session-Token": "demo-teacher-c2"}
            r = c.get("/api/teacher/lessons/" + lesson["lesson_id"], headers=C2)
            assert r.status_code == 403, r.text
            assert r.json()["fail_code"] == "FAIL_AUTHZ"

            t = _new_task(c, "C2 越权尝试", "g")
            r = c.post("/api/teacher/lessons/" + lesson["lesson_id"] + "/publish",
                       headers=C2, json={"task_id": t["task_id"]})
            assert r.status_code == 403, r.text
            # 越权必须是 403 而不是 500：如果契约错误被兜底包装成 FAIL_DB，
            # 这里会变成 502/500，"无权"就被伪装成"服务故障"。
            assert r.json()["fail_code"] == "FAIL_AUTHZ"
        finally:
            appmod.DEMO_SESSIONS.pop("demo-teacher-c2", None)

        # 越权失败必须原子：课次上不能留下任何修订
        r = c.get("/api/teacher/lessons/" + lesson["lesson_id"], headers=TEACHER)
        assert r.json()["revision_nos"] == []


def test_http_unknown_lesson_is_404_and_identity_is_400(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.get("/api/teacher/lessons/LSN-DOES-NOT-EXIST", headers=TEACHER)
        assert r.status_code == 404, r.text
        assert r.json()["fail_code"] == "FAIL_NOT_FOUND"

        r = c.post("/api/teacher/lessons", headers=TEACHER,
                   json={"class_id": SYN["class_1"], "project_title": "p",
                         "lesson_title": "l", "user_id": "U-EVIL"})
        assert r.status_code == 400, r.text
        assert r.json()["fail_code"] == "FAIL_SCHEMA"


def test_http_student_cannot_create_lesson(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.post("/api/teacher/lessons", headers=STUDENT,
                   json={"class_id": SYN["class_1"], "project_title": "p",
                         "lesson_title": "l"})
        assert r.status_code == 403, r.text
        assert r.json()["fail_code"] == "FAIL_AUTHZ"
