# -*- coding: utf-8 -*-
"""Round-7 REAL-MODEL end-to-end demo over HTTP (the same path the GUI uses).

What this proves, and what it does not:
  * PROVES: a real DeepSeek flash model drives the SAME /api/agent/turn endpoint
    the browser uses, across 6 HTTP requests on ONE thread_id, with the context
    carried by the persistent SqliteSaver checkpoint (not by Python memory);
    a safety-keyword escalation reaches the ANOMALY channel only after an
    explicit human CONFIRM, and the teacher safety queue then shows it first.
  * DOES NOT PROVE: real PostgreSQL, real image understanding, production auth.
    SQLite + SqliteSaver remain a LOCAL SUBSTITUTE (HALT-4 still open).

Cost: this script calls the paid DeepSeek API (6 model calls). It reads the key
at runtime and never prints it (sha256[:8] fingerprint only). All synthetic data.
"""
from __future__ import annotations
import json
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import httpx

from src.agent.model_router import make_real_router
from src.api.app import V2Application, make_server

CRED = r"C:/Users/Lenovo/.codex/config.toml.bak"
STUDENT = {"X-Session-Token": "demo-student-a"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}
THREAD = "HTTP-MT-7"


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="v2http7-")
    app = V2Application(os.path.join(tmp, "biz.db"), os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"),
                        router_factory=lambda: make_real_router(CRED))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = "http://127.0.0.1:" + str(srv.server_address[1])
    out = {"base_url": base, "thread_id": THREAD, "turns": []}
    try:
        with httpx.Client(base_url=base, timeout=90) as c:
            def turn(mode, message=None, action=None):
                body = {"mode": mode, "thread_id": THREAD}
                if message is not None:
                    body["message"] = message
                if action is not None:
                    body["confirm_action"] = action
                r = c.post("/api/agent/turn", headers=STUDENT, json=body)
                return r.status_code, r.json()

            t1 = turn("start", "今天要做什么")
            t2 = turn("turn", "那第二步怎么理解")
            t3 = turn("turn", "第二步还不会，帮我记录")
            t4 = turn("resume", action="CONFIRM")
            t5 = turn("turn", "现在还有焦味，帮我上报")
            t6 = turn("resume", action="CONFIRM")
            q = c.get("/api/anomaly/queue?class_id=C1-SYN", headers=TEACHER)
            forbidden = c.get("/api/anomaly/queue?class_id=C1-SYN", headers=STUDENT)
        for name, (status, body) in (("T1", t1), ("T2", t2), ("T3", t3),
                                     ("T4", t4), ("T5", t5), ("T6", t6)):
            out["turns"].append({
                "turn": name, "http_status": status, "intent": body.get("intent"),
                "answer": body.get("answer"), "next": body.get("next"),
                "write_kind": body.get("write_kind"),
                "safety_level": body.get("safety_level"),
                "created": body.get("created"),
                "difficulty_count": body.get("difficulty_count"),
                "anomaly_report_count": body.get("anomaly_report_count"),
                "operation_id": body.get("operation_id"),
            })
        out["teacher_queue_status"] = q.status_code
        out["teacher_queue"] = q.json()
        out["student_queue_status"] = forbidden.status_code
        out["student_queue_fail_code"] = forbidden.json().get("fail_code")

        # ---- honest assertions (no claim beyond what really happened) ----
        checks = {
            "T1_ASK_TODAY_TASK": t1[1].get("intent") == "ASK_TODAY_TASK",
            "T2_ASK_STEP_KNOWLEDGE": t2[1].get("intent") == "ASK_STEP_KNOWLEDGE",
            "T3_interrupt_no_write": (t3[1].get("next") == ["human_confirm"]
                                      and t3[1].get("difficulty_count") == 0
                                      and t3[1].get("anomaly_report_count") == 0),
            "T4_confirmed_difficulty": (t4[1].get("created") is True
                                        and t4[1].get("difficulty_count") == 1),
            "T5_safety_escalation": (t5[1].get("next") == ["human_confirm"]
                                     and t5[1].get("write_kind") == "anomaly"
                                     and t5[1].get("safety_level") in ("STOP", "WARN")
                                     and t5[1].get("anomaly_report_count") == 0),
            "T6_anomaly_confirmed": (t6[1].get("created") is True
                                     and t6[1].get("anomaly_report_count") == 1),
            "teacher_queue_ok": q.status_code == 200,
            "queue_top_is_safety": (q.json().get("queue") and
                                    q.json()["queue"][0]["category"] == "SAFETY"),
            "queue_status_student_reported": (q.json().get("queue") and
                                              q.json()["queue"][0]["status"] == "student_reported"),
            "student_queue_forbidden": (forbidden.status_code == 403
                                        and forbidden.json().get("fail_code") == "FAIL_AUTHZ"),
        }
        out["checks"] = checks
        out["all_checks_passed"] = all(checks.values())

        # trace privacy: no plaintext student id, no key material
        with open(os.path.join(tmp, "trace.jsonl"), "r", encoding="utf-8") as fh:
            trace = fh.read()
        out["trace_privacy"] = {
            "plaintext_user_id_present": "U-SYN-A" in trace,
            "user_hash_present": "user_hash" in trace,
            "sk_fragment_present": "sk-" in trace,
            "bytes": len(trace.encode("utf-8")),
        }
        out["note"] = ("real DeepSeek flash over HTTP; SQLite/SqliteSaver LOCAL SUBSTITUTE; "
                       "real PostgreSQL NOT PERFORMED")
        path = os.path.join(tmp, "http-multiturn-result.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        print("RESULT_FILE=" + path)
        return 0 if out["all_checks_passed"] else 3
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    sys.exit(main())