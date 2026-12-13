# -*- coding: utf-8 -*-
"""Round-9 / m04739 req.3: 课堂闭环的「人」这一侧 —— 学生看到自己的困难与教师反馈。

Round 7-8 已经能：学生提问、记录困难、上报异常；教师看队列并显式核验。
缺的是闭环的最后一格：**学生能不能看到教师已经处理过自己那条困难**，
以及教师的困难视图里**能不能一眼看到"这条是否已有核验"**，
而两处都不许把学生自报的 student_reported 偷换成已核验（F09）。

REAL loopback HTTP + real SQLite business DB. NOT a PostgreSQL test.
"""
import os
import sys
import threading
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api.app import V2Application, make_server

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}


@pytest.fixture()
def server(tmp_path):
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown(); srv.server_close(); th.join(timeout=5)


def _record_difficulty(c, tid, headers=SA):
    """学生走完整闭环：start -> interrupt（零写）-> resume CONFIRM（写 1+1）。"""
    r = c.post("/api/agent/turn", headers=headers,
               json={"mode": "start", "thread_id": tid,
                     "message": "第二步还不会，帮我记录"}).json()
    assert r["next"] == ["human_confirm"]
    assert r["difficulty_count"] == 0  # 确认前业务库不变
    op = r["operation_id"]
    r2 = c.post("/api/agent/turn", headers=headers,
                json={"mode": "resume", "thread_id": tid,
                      "confirm_action": "CONFIRM"}).json()
    assert r2["created"] is True and r2["operation_id"] == op
    return op


def _my(c, headers=SA):
    return c.get("/api/my/records", headers=headers)


def _verify_difficulty(c, rid, op, verdict="teacher_verified", comment="合成核验"):
    """教师显式核验一条困难记录（独立核验表 + 审计行）。

    注意：与 /api/anomaly/verify 是两个不同的表。这里核验的是
    DifficultyRecordRow，落 VerificationRecordRow；身份 teacher_user_id
    由 TrustedContext 注入，payload 里没有身份字段。
    """
    return c.post("/api/teacher/verify_difficulty", headers=TEACHER,
                  json={"operation_id": op, "record_id": rid,
                        "training_run_id": "TR-SYN-A", "class_id": "C1-SYN",
                        "verdict": verdict, "comment": comment})


def test_R9F1_student_sees_own_record_without_feedback(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        assert _my(c).json()["count"] == 0  # 还没有任何记录
        op = _record_difficulty(c, "T-R9F1")
        j = _my(c).json()
        assert j["ok"] is True and j["count"] == 1
        rec = j["records"][0]
        assert rec["operation_id"] == op
        assert rec["status"] == "student_reported"      # F09
        assert rec["teacher_feedback"] is None          # 教师还没看
        assert j["verified_count"] == 0
        assert j["feedback_readable"] is True


def test_R9F2_teacher_verification_shows_as_feedback_but_status_never_flips(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        _record_difficulty(c, "T-R9F2")
        rec = _my(c).json()["records"][0]
        rid = rec["record_id"]
        # 教师显式核验：只写独立核验表 + 审计行
        v = _verify_difficulty(c, rid, "OP-R9F2-V1")
        assert v.status_code == 200
        j = _my(c).json()
        rec = j["records"][0]
        assert rec["teacher_feedback"] is not None
        assert rec["teacher_feedback"]["verdict"] == "teacher_verified"
        # 硬不变量：学生自报状态一个字符都没变（F09）
        assert rec["status"] == "student_reported"
        assert j["verified_count"] == 1
        # 业务库里难度记录本身也没被改写
        with app.Session() as s:
            from src.persistence.models import DifficultyRecordRow
            from sqlalchemy import select
            row = s.execute(select(DifficultyRecordRow).where(
                DifficultyRecordRow.record_id == rid)).scalars().first()
            assert row.status == "student_reported"


def test_R9F3_needs_revision_is_not_counted_as_verified(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        _record_difficulty(c, "T-R9F3")
        rid = _my(c).json()["records"][0]["record_id"]
        _verify_difficulty(c, rid, "OP-R9F3-V1", verdict="needs_revision")
        j = _my(c).json()
        assert j["records"][0]["teacher_feedback"]["verdict"] == "needs_revision"
        assert j["verified_count"] == 0                 # 需修改 != 核验通过
        assert j["records"][0]["status"] == "student_reported"


def test_R9F4_other_student_cannot_see_my_record(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        _record_difficulty(c, "T-R9F4")
        mine = _my(c).json()
        assert mine["count"] == 1
        # 学生乙的会话映射到自己的 run_b，看不到学生甲的任何记录
        other = _my(c, headers=SB).json()
        assert other["ok"] is True and other["count"] == 0
        assert other["training_run_id"] != mine["training_run_id"]
        assert "DR-" not in str(other["records"])


def test_R9F5_teacher_view_marks_verification_without_rewriting_status(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        _record_difficulty(c, "T-R9F5")
        before = c.get("/api/teacher/difficulties",
                       params={"class_id": "C1-SYN"}, headers=TEACHER).json()
        assert before["count"] == 1
        assert before["records"][0]["has_teacher_verification"] is False
        assert before["records"][0]["teacher_verification"] is None
        assert before["verified_count"] == 0
        rid = before["records"][0]["record_id"]
        _verify_difficulty(c, rid, "OP-R9F5-V1")
        after = c.get("/api/teacher/difficulties",
                      params={"class_id": "C1-SYN"}, headers=TEACHER).json()
        rec = after["records"][0]
        assert rec["has_teacher_verification"] is True
        assert rec["teacher_verification"]["verdict"] == "teacher_verified"
        assert after["verified_count"] == 1
        assert rec["status"] == "student_reported"       # F09 仍然不变
        assert "不等于" in after["note"]


def test_R9F6_cross_class_teacher_view_still_403(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        _record_difficulty(c, "T-R9F6")
        a = c.get("/api/teacher/difficulties",
                  params={"class_id": "C2-SYN"}, headers=TEACHER)
        assert a.status_code == 403 and a.json()["fail_code"] == "FAIL_AUTHZ"
        # 学生访问教师视图仍然 403（不能靠新字段绕过）
        b = c.get("/api/teacher/difficulties",
                  params={"class_id": "C1-SYN"}, headers=SA)
        assert b.status_code == 403


def test_R9F7_pages_carry_the_flow_and_the_new_endpoint(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        s = c.get("/").text
        assert "/api/my/records" in s and "loadFeedback" in s
        assert 'aria-labelledby="difficulty-title"' in s
        assert 'data-action="previewDifficulty"' in s
        assert 'id="confirmActions" hidden' in s
        assert 'data-action="resumeAct" data-value="CONFIRM"' in s
        assert "student_reported" in s and "不会" in s
        t = c.get("/teacher").text
        assert "教师操作流程" in t and "renderDiff" in t
        assert "teacher_verified" in t and "student_reported" in t
        # 原有断言不许被破坏（test_integration_modules / test_api 依赖它们）
        assert "学生端" in s and "teacher_verified" in t
