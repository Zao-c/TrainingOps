"""REAL loopback HTTP integration tests for src/api.

A real ThreadingHTTPServer is started in a background thread and driven with
httpx. Real SQLite business DB, real persistent SqliteSaver, real LangGraph
graph. NOT a Mock. Still a LOCAL SUBSTITUTE for PostgreSQL / real model E2E.
"""
import json
import os
import threading
import sys
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import pytest
import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api.app import V2Application, make_server, DEMO_SESSIONS
from src.persistence.seed import SYN

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}


@pytest.fixture()
def server(tmp_path):
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"), rag_source="none")
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def agent(c, tid, message, headers=SA):
    return c.post("/api/agent/turn", headers=headers,
                  json={"mode": "start", "thread_id": tid, "message": message}).json()


def resume(c, tid, action, headers=SA, start_message=None):
    if start_message:
        agent(c, tid, start_message, headers)
    return c.post("/api/agent/turn", headers=headers,
                  json={"mode": "resume", "thread_id": tid,
                        "confirm_action": action}).json()


def test_health_and_pages(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        h = c.get("/api/health").json()
        assert h["ok"] is True and h["halt_4_open"] is True
        assert "SQLite" in h["db"] and "SqliteSaver" in h["checkpointer"]
        assert c.get("/").status_code == 200 and "学生端" in c.get("/").text
        assert c.get("/teacher").status_code == 200 and "teacher_verified" in c.get("/teacher").text


def test_session_is_masked_and_identity_is_server_injected(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/session", headers=SA).json()
        assert j["ok"] is True and "user_hash" in j["identity"]
        assert SYN["student_a"] not in json.dumps(j, ensure_ascii=False)
        r = c.get("/api/session").json()
        assert r["fail_code"] == "FAIL_AUTHZ"


def test_P01_F11_forged_identity_in_body_rejected(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = c.post("/api/agent/turn", headers=SA,
                   json={"mode": "start", "thread_id": "T-FORGE", "message": "hi",
                         "user_id": "ATTACKER", "role": "admin"})
        assert r.status_code == 400
        j = r.json()
        assert j["fail_code"] == "FAIL_SCHEMA"
        assert "user_id" in j["detail"]["leaked_identity_fields"]
        assert j["detail"]["also"] == "FAIL_AUTHZ"


def test_S2_S3_readonly_routes(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = agent(c, "T-API-1", "今天要做什么")
        assert r["intent"] == "ASK_TODAY_TASK" and SYN["task_version"] in r["answer"]
        r2 = agent(c, "T-API-2", "第二步如何理解")
        assert r2["intent"] == "ASK_STEP_KNOWLEDGE"
        assert r2["error_code"] in (None, "")
        j = c.get("/api/materials", params={"q": "轨迹规划"}, headers=SA).json()
        assert j["ok"] is True
        assert all(e["evidence_id"].startswith("EV-SYN-") for e in j["data"]["evidences"])


def test_S4_interrupt_then_F01_cancel_writes_nothing(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = agent(c, "T-API-3", "第二步还不会，帮我记录")
        assert r["next"] == ["human_confirm"]
        assert r["difficulty_count"] == 0
        assert r["interrupt_value"]["choices"] == ["CONFIRM", "MODIFY", "CANCEL"]
        assert r["interrupt_value"]["operation_id"].startswith("OP-SYN-")
        r2 = resume(c, "T-API-3", "CANCEL")
        assert r2["difficulty_count"] == 0 and r2["audit_count"] == 0
        assert r2["next"] == []


def test_S5_confirm_and_E2E_S6_teacher_view(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = agent(c, "T-API-4", "第二步还不会，帮我记录")
        op = r["operation_id"]
        r2 = resume(c, "T-API-4", "CONFIRM")
        assert r2["created"] is True and r2["readback_found"] is True
        assert r2["difficulty_count"] == 1 and r2["audit_count"] == 1
        assert r2["operation_id"] == op
        v = c.get("/api/teacher/difficulties", params={"class_id": "C1-SYN"},
                  headers=TEACHER).json()
        assert v["ok"] is True and v["count"] == 1
        assert v["records"][0]["status"] == "student_reported"  # F09
        assert "不等于" in v["note"]


def test_F10_teacher_other_class_and_F02_cross_class_are_403(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        a = c.get("/api/teacher/difficulties", params={"class_id": "C2-SYN"}, headers=TEACHER)
        assert a.status_code == 403 and a.json()["fail_code"] == "FAIL_AUTHZ"
        b = c.get("/api/lesson", headers=SB)
        assert b.status_code == 403 and b.json()["fail_code"] == "FAIL_AUTHZ"
        st = c.get("/api/teacher/difficulties", params={"class_id": "C1-SYN"}, headers=SA)
        assert st.status_code == 403


def test_trace_is_desensitised(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        agent(c, "T-API-5", "今天要做什么")
        j = c.get("/api/trace", params={"limit": 20}, headers=SA).json()
        assert j["ok"] is True and len(j["events"]) >= 1
        assert SYN["student_a"] not in json.dumps(j, ensure_ascii=False)
        assert all("user_hash" in e for e in j["events"])
        assert all("user_id" not in e for e in j["events"])


def test_HTTP_layer_checkpoint_survives_application_restart(tmp_path):
    """Restart = a NEW V2Application over the SAME db/ckpt files."""
    db, ckpt, tr = (str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                    str(tmp_path / "trace.jsonl"))
    app1 = V2Application(db, ckpt, tr)
    srv1 = make_server(app1, "127.0.0.1", 0)
    th1 = threading.Thread(target=srv1.serve_forever, daemon=True)
    th1.start()
    with httpx.Client(base_url="http://127.0.0.1:" + str(srv1.server_address[1]), timeout=10) as c:
        r = agent(c, "THREAD-HTTP-RESTART", "第二步还不会，帮我记录")
        assert r["next"] == ["human_confirm"] and r["difficulty_count"] == 0
        op = r["operation_id"]
    srv1.shutdown(); srv1.server_close(); th1.join(timeout=5)

    app2 = V2Application(db, ckpt, tr)   # fresh process-like state, same files
    srv2 = make_server(app2, "127.0.0.1", 0)
    th2 = threading.Thread(target=srv2.serve_forever, daemon=True)
    th2.start()
    try:
        with httpx.Client(base_url="http://127.0.0.1:" + str(srv2.server_address[1]), timeout=10) as c:
            r2 = resume(c, "THREAD-HTTP-RESTART", "CONFIRM")
            assert r2["operation_id"] == op       # NOT regenerated
            assert r2["created"] is True and r2["readback_found"] is True
            assert r2["difficulty_count"] == 1 and r2["audit_count"] == 1
            assert r2["next"] == []
    finally:
        srv2.shutdown(); srv2.server_close(); th2.join(timeout=5)
