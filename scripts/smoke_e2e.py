"""Real end-to-end smoke over a REAL loopback HTTP server.

Prints each step as one JSON line (real stdout). Uses httpx against a
ThreadingHTTPServer started in a background thread, then shuts it down.
This is a REAL local HTTP + real SQLite + real persistent Checkpoint run,
NOT a Mock. It is still a LOCAL SUBSTITUTE for PostgreSQL / real model E2E.
"""
import json
import os
import sys
import threading
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx

from src.api.app import V2Application, make_server


def emit(label, obj):
    print(json.dumps({"step": label, **obj}, ensure_ascii=False), flush=True)


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tag = uuid.uuid4().hex[:8]
    evdir = os.path.join(root, "reports", "phase-01", "test-evidence")
    os.makedirs(evdir, exist_ok=True)
    app = V2Application(
        os.path.join(evdir, "smoke-" + tag + ".db"),
        os.path.join(evdir, "smoke-" + tag + "-ckpt.db"),
        os.path.join(evdir, "smoke-" + tag + "-trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = "http://127.0.0.1:" + str(srv.server_address[1])
    sa = {"X-Session-Token": "demo-student-a"}
    teacher = {"X-Session-Token": "demo-teacher-1"}
    try:
        with httpx.Client(base_url=base, timeout=10.0) as c:
            emit("health", c.get("/api/health").json())
            emit("session_masked", c.get("/api/session", headers=sa).json())
            emit("forged_identity_rejected", c.post("/api/agent/turn", headers=sa,
                 json={"mode": "start", "thread_id": "T-FORGE", "message": "hi",
                       "user_id": "ATTACKER"}).json())
            emit("S2_today_task", _agent(c, sa, "T-SMOKE-1", "今天要做什么"))
            emit("S3_evidence", _agent(c, sa, "T-SMOKE-2", "第二步如何理解"))
            emit("S4_proposal_pauses", _agent(c, sa, "T-SMOKE-3", "第二步还不会，帮我记录"))
            emit("F01_cancel", _resume(c, sa, "T-SMOKE-3", "CANCEL"))
            emit("S5_confirm", _resume(c, sa, "T-SMOKE-4", "CONFIRM",
                                       start_message="第二步还不会，帮我记录"))
            emit("E2E_S6_teacher_view", c.get("/api/teacher/difficulties",
                 params={"class_id": "C1-SYN"}, headers=teacher).json())
            emit("F10_teacher_other_class", c.get("/api/teacher/difficulties",
                 params={"class_id": "C2-SYN"}, headers=teacher).json())
            emit("F02_cross_class_lesson", c.get("/api/lesson",
                 headers={"X-Session-Token": "demo-student-b"}).json())
            emit("masked_trace", {"events": app.recent_trace(6)})
        return 0
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


def _agent(c, headers, tid, message):
    return c.post("/api/agent/turn", headers=headers,
                  json={"mode": "start", "thread_id": tid, "message": message}).json()


def _resume(c, headers, tid, action, start_message=None):
    if start_message:
        _agent(c, headers, tid, start_message)
    return c.post("/api/agent/turn", headers=headers,
                  json={"mode": "resume", "thread_id": tid,
                        "confirm_action": action}).json()


if __name__ == "__main__":
    sys.exit(main())
