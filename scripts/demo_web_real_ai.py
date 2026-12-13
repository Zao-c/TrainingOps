# -*- coding: utf-8 -*-
"""Round-8 (m04212 任务一): REAL model driving the ACTUAL web page backend.

This is the script that answers the first hand-off question: "网页里是否已经真正用上 AI".

It starts the SAME V2Application the browser talks to (scripts/run_demo.py), but
with a real DeepSeek flash router injected through router_factory. Every request
below goes through the same /api/agent/turn and /api/anomaly/* endpoints the
page's buttons call, so nothing here is a private back door.

Scenarios covered (all synthetic text, no student data):
  1. 今天要做什么            -> real model picks ASK_TODAY_TASK
  2. 连续追问 (mode=turn)     -> context carried by the persistent checkpoint
  3. 学习困难记录 + 人工确认   -> interrupt, then a second process confirms
  4. 设备异常上报（冒烟/焦味） -> safety escalation, still needs confirmation
  5. 教师队列 + 教师核验       -> the teacher can finally ACT, not only look

Honest reporting rules baked into this script:
  * every turn records router_mode / router_degraded, so a degraded call is never
    printed as AI success;
  * the key is read at runtime and never printed (sha256[:8] fingerprint only);
  * SQLite + SqliteSaver remain LOCAL SUBSTITUTES; real PostgreSQL is NOT tested.

Cost: this calls the paid DeepSeek API (7-8 model calls).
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
OUT_DIR = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
STUDENT = {"X-Session-Token": "demo-student-a"}
STUDENT_B = {"X-Session-Token": "demo-student-b"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}
THREAD = "WEB-REAL-8"


def main() -> int:
    if not os.path.isfile(CRED):
        print("SKIP: credential file not found; refusing to claim a real-model run.")
        return 2
    if not os.path.isdir(OUT_DIR):
        os.makedirs(OUT_DIR)
    tmp = tempfile.mkdtemp(prefix="v2web8-")
    app = V2Application(os.path.join(tmp, "biz.db"), os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"),
                        router_factory=lambda: make_real_router(CRED),
                        use_rag=True)
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = "http://127.0.0.1:" + str(srv.server_address[1])
    out = {"base_url": base, "thread_id": THREAD, "turns": [], "health": None}
    try:
        with httpx.Client(base_url=base, timeout=120) as c:
            out["health"] = c.get("/api/health").json()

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
            q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"},
                      headers=TEACHER)
            forbidden_q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"},
                                headers=STUDENT_B)
            verify_body = {
                "operation_id": "OP-WEB-VERIFY-8",
                "report_id": (t6[1].get("interrupt_value") or {}).get("proposal_id") or "",
                "class_id": "C1-SYN", "verdict": "teacher_verified"}
            # report_id must be the committed record id, read from the teacher queue
            qj = q.json()
            if qj.get("queue"):
                verify_body["report_id"] = qj["queue"][0]["record_id"]
            v = c.post("/api/anomaly/verify", headers=TEACHER, json=verify_body)
            q2 = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"},
                       headers=TEACHER)
            student_verify = c.post("/api/anomaly/verify", headers=STUDENT,
                                    json=verify_body)

        for name, (status, body) in (("T1_task", t1), ("T2_followup", t2),
                                     ("T3_difficulty_interrupt", t3),
                                     ("T4_confirm", t4),
                                     ("T5_anomaly_interrupt", t5),
                                     ("T6_confirm", t6)):
            meta = body.get("route_meta") or {}
            out["turns"].append({
                "turn": name, "http_status": status,
                "router_mode": body.get("router_mode"),
                "router_degraded": body.get("router_degraded"),
                "model_tool_call": meta.get("model_tool_call"),
                "latency_ms": meta.get("latency_ms"),
                "intent": body.get("intent"),
                "answer": body.get("answer"),
                "next": body.get("next"),
                "write_kind": body.get("write_kind"),
                "safety_level": body.get("safety_level"),
                "safety_advisory": body.get("safety_advisory"),
                "created": body.get("created"),
                "difficulty_count": body.get("difficulty_count"),
                "anomaly_report_count": body.get("anomaly_report_count"),
                "operation_id": body.get("operation_id"),
            })
        out["teacher_queue_status"] = q.status_code
        out["teacher_queue"] = qj
        out["student_b_queue_status"] = forbidden_q.status_code
        out["student_b_queue_fail_code"] = forbidden_q.json().get("fail_code")
        out["verify_status"] = v.status_code
        out["verify"] = v.json()
        out["queue_after_verify"] = q2.json()
        out["student_verify_status"] = student_verify.status_code
        out["student_verify_fail_code"] = student_verify.json().get("fail_code")

        h = out["health"]
        checks = {
            "health_says_real_model": h.get("router_mode") == "real_model",
            "health_exposes_fingerprint_not_key": bool(
                (h.get("router_detail") or {}).get("key_fingerprint"))
                and "sk-" not in json.dumps(h, ensure_ascii=False),
            "T1_ASK_TODAY_TASK": t1[1].get("intent") == "ASK_TODAY_TASK",
            "T1_answer_has_task_version": "TV-SYN-001" in (t1[1].get("answer") or ""),
            "T1_not_degraded": t1[1].get("router_degraded") is False,
            "T2_ASK_STEP_KNOWLEDGE": t2[1].get("intent") == "ASK_STEP_KNOWLEDGE",
            # A retrieval miss is legitimate (a follow-up carries few content
            # words). What is NOT allowed is inventing a source, so we accept
            # either a real authorized citation or an explicit refusal.
            "T2_grounded_or_honest": ("synthetic/" in (t2[1].get("answer") or "")
                                      or "不虚构来源" in (t2[1].get("answer") or "")),
            "T2_no_fake_citation": (("synthetic/" in (t2[1].get("answer") or ""))
                                    or ("不是检索到的资料片段" in (t2[1].get("answer") or ""))
                                    or ("不虚构来源" in (t2[1].get("answer") or ""))),
            "T2_route_not_degraded": t2[1].get("router_degraded") is False,
            "T3_interrupt_no_write": (t3[1].get("next") == ["human_confirm"]
                                      and t3[1].get("difficulty_count") == 0
                                      and t3[1].get("anomaly_report_count") == 0
                                      and t3[1].get("write_kind") == "difficulty"),
            "T4_confirmed_difficulty": (t4[1].get("created") is True
                                        and t4[1].get("difficulty_count") == 1),
            "T5_safety_escalation": (t5[1].get("next") == ["human_confirm"]
                                     and t5[1].get("write_kind") == "anomaly"
                                     and t5[1].get("safety_level") in ("STOP", "WARN")
                                     and t5[1].get("anomaly_report_count") == 0),
            "T5_advisory_tells_student_to_stop": (
                "停止" in (t5[1].get("safety_advisory") or "")
                and "教师" in (t5[1].get("safety_advisory") or "")),
            # m04212: never imply the system already notified a teacher, stopped
            # the machine, or completed a safety disposition.
            "T5_no_false_safety_claim": not any(
                k in ((t5[1].get("safety_advisory") or "") + (t5[1].get("answer") or ""))
                for k in ("已通知", "已停机", "已断电", "已完成处置", "已自动")),
            "T6_anomaly_confirmed": (t6[1].get("created") is True
                                     and t6[1].get("anomaly_report_count") == 1),
            "teacher_queue_ok": q.status_code == 200,
            "queue_top_is_safety": bool(qj.get("queue")) and qj["queue"][0]["category"] == "SAFETY",
            "queue_status_student_reported": bool(qj.get("queue"))
                and qj["queue"][0]["status"] == "student_reported",
            "student_b_queue_forbidden": (forbidden_q.status_code == 403
                                          and forbidden_q.json().get("fail_code") == "FAIL_AUTHZ"),
            "teacher_verify_writes": (v.status_code == 200 and v.json().get("writes") == 1),
            "verify_keeps_student_reported": bool(q2.json().get("queue"))
                and q2.json()["queue"][0]["status"] == "student_reported"
                and q2.json()["queue"][0]["verified"] is True,
            "student_cannot_verify": (student_verify.status_code == 403
                                      and student_verify.json().get("fail_code") == "FAIL_AUTHZ"),
        }
        out["checks"] = checks
        out["all_checks_passed"] = all(checks.values())

        with open(os.path.join(tmp, "trace.jsonl"), "r", encoding="utf-8") as fh:
            trace = fh.read()
        out["trace_privacy"] = {
            "plaintext_user_id_present": "U-SYN-A" in trace,
            "user_hash_present": "user_hash" in trace,
            "sk_fragment_present": "sk-" in trace,
            "bytes": len(trace.encode("utf-8")),
        }
        # the page itself must never carry the credential
        with httpx.Client(base_url=base, timeout=30) as c:
            page = c.get("/").text
            tpage = c.get("/teacher").text
        out["page_privacy"] = {
            "student_page_has_badge": 'id="badge"' in page,
            "teacher_page_has_verify": "/api/anomaly/verify" in tpage,
            "secret_in_pages": ("sk-" in page or "sk-" in tpage),
        }
        out["note"] = ("real DeepSeek flash driving the SAME HTTP endpoints the web page uses; "
                       "SQLite/SqliteSaver LOCAL SUBSTITUTE; real PostgreSQL NOT PERFORMED")

        rpath = os.path.join(OUT_DIR, "web-real-ai-result.json")
        with open(rpath, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        with open(os.path.join(OUT_DIR, "web-real-ai-trace.jsonl"), "w",
                  encoding="utf-8") as fh:
            fh.write(trace)
        print(json.dumps({"checks": checks, "all_checks_passed": out["all_checks_passed"],
                          "trace_privacy": out["trace_privacy"],
                          "page_privacy": out["page_privacy"]},
                         ensure_ascii=False, indent=2))
        print("RESULT_FILE=" + rpath)
        return 0 if out["all_checks_passed"] else 3
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    sys.exit(main())
