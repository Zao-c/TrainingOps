#!/usr/bin/env python
"""Round-9 real demo: student/teacher flow + retrieval-vs-route + degraded honesty.

Runs against a REAL local V2Application server over real loopback HTTP and
a REAL deepseek-flash endpoint when --credential-file is given. It never
prints the credential: only a sha256[:8] fingerprint.

Third server (bad base_url) proves the UI/API tell the truth when the real
model endpoint fails: degraded -> UNKNOWN -> ROUTER_DEGRADED, no fake success.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import httpx  # noqa: E402

from src.agent.model_router import make_real_router  # noqa: E402
from src.api.app import V2Application, make_server  # noqa: E402

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TE = {"X-Session-Token": "demo-teacher-1"}
OUT_DIR = os.path.join(ROOT, "reports", "phase-01", "test-evidence")

CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:600]})
    print(("PASS " if ok else "FAIL ") + name + ("  " + str(detail)[:200] if detail else ""))
    return ok


def serve(app):
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


def make_app(tmp, name, router_factory=None, use_rag=False):
    d = os.path.join(tmp, name)
    os.makedirs(d, exist_ok=True)
    app = V2Application(os.path.join(d, "biz.db"), os.path.join(d, "ckpt.db"),
                        os.path.join(d, "trace.jsonl"),
                        router_factory=router_factory, use_rag=use_rag)
    return app


def fingerprint(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:8]

def turn(c, mode, tid, **kw):
    body = {"mode": mode, "thread_id": tid}
    body.update(kw)
    r = c.post("/api/agent/turn", headers=SA, json=body)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"raw": r.text[:400]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--credential-file", default="")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--skip-real", action="store_true")
    a = ap.parse_args(argv)

    tmp = tempfile.mkdtemp(prefix="v2r9-")
    result = {"demo": "round9", "tmp": tmp}
    servers = []

    app_a = make_app(tmp, "local")
    srv_a, base_a = serve(app_a)
    servers.append(srv_a)
    with httpx.Client(base_url=base_a, timeout=30) as c:
        h = c.get("/api/health").json()
        result["health_local"] = h
        check("A1 local health says local_substitute", h["router_mode"] == "local_substitute", h["router"])
        check("A2 local health has no key fingerprint", "key_fingerprint" not in json.dumps(h))
        check("A3 model_role is intent_routing_only", h.get("model_role") == "intent_routing_only")
        check("A4 db label admits local substitute", "LOCAL SUBSTITUTE" in h["db"], h["db"])
        check("A5 persistence block present", isinstance(h.get("persistence"), dict) and "core" in h["persistence"])
        page = c.get("/student").text
        result["student_page_ok"] = {"has_role_note": "模型只负责判断你的意图" in page,
                                      "has_no_sk": "sk-" not in page}
        check("A6 student page states model role", "模型只负责判断你的意图" in page)
        check("A7 student page has no sk- literal", "sk-" not in page)
        check("A8 student page shows source panel", "id=\"source\"" in page and "paintSource" in page)
        check("A9 student page shows feedback flow", "/api/my/records" in page and "loadFeedback" in page)
        tpage = c.get("/teacher").text
        check("A10 teacher page shows diff+verify view",
              ("renderDiff" in tpage) and ("/api/teacher/verify_difficulty" in tpage)
              and ("verifyDiff" in tpage), "renderDiff/verifyDiff/verify_difficulty")
        check("A11 teacher page warns no auto-notify",
              ("自动通知" in tpage) and ("停机" in tpage) and ("不会" in tpage), "warnbox")

    cred = a.credential_file
    if cred and not a.skip_real:
        fp = fingerprint(cred)
        # NOTE: this is sha256 of the credential FILE bytes, not of the key value.
        # The app's own key_fingerprint (sha256 of the key) is never exposed by
        # /api/health any more, so it is intentionally absent from this evidence.
        result["credential_file_fingerprint"] = fp
        print("CREDENTIAL_FILE_FINGERPRINT=" + fp + " (bytes of the file only; value never printed)")

        def rf():
            return make_real_router(cred, base_url=(a.base_url or None), model=a.model)

        app_b = make_app(tmp, "real", router_factory=rf, use_rag=True)
        srv_b, base_b = serve(app_b)
        servers.append(srv_b)
        with httpx.Client(base_url=base_b, timeout=180) as c:
            hb = c.get("/api/health").json()
            result["health_real"] = hb
            rd = hb.get("router_detail") or {}
            check("B1 real health router_mode=real_model", hb["router_mode"] == "real_model", hb["router"])
            check("B2 real health hides key fingerprint", "key_fingerprint" not in json.dumps(hb))
            check("B3 real health key_configured true", rd.get("key_configured") is True)
            check("B4 real health model_id", rd.get("model_id") == a.model, rd.get("model_id"))
            check("B5 real health rag enabled", hb.get("rag_enabled") is True)

            tid = "R9-FLOW-1"
            st, j1 = turn(c, "start", tid, message="今天要做什么")
            result["t1"] = j1
            check("B6 T1 http 200", st == 200, st)
            check("B7 T1 routed to lesson task", j1.get("intent") == "ASK_TODAY_TASK", j1.get("intent"))
            check("B8 T1 answer cites task version", "TV-SYN-001" in str(j1.get("answer")), str(j1.get("answer"))[:120])
            check("B9 T1 router not degraded", j1.get("router_degraded") is not True)

            st, j2 = turn(c, "turn", tid, message="那第二步怎么理解")
            result["t2"] = j2
            check("B10 T2 routed to knowledge", j2.get("intent") == "ASK_STEP_KNOWLEDGE", j2.get("intent"))
            rs = j2.get("retrieval_status")
            check("B11 T2 declares retrieval status", rs in ("HIT", "MISS_TASKBOOK_FALLBACK", "MISS_NO_MATCH", "NO_AUTHORIZED_MATERIAL"), rs)
            check("B12 T2 declares data source", j2.get("data_source") in ("authorized_course_material", "current_task_book", "none"), j2.get("data_source"))
            check("B13 T2 is not a router failure", j2.get("failure_kind") != "ROUTER_DEGRADED", j2.get("failure_kind"))

            st, j3 = turn(c, "turn", tid, message="第二步还不会，帮我记录")
            result["t3"] = j3
            op = j3.get("operation_id")
            check("B14 T3 waits for confirmation", list(j3.get("next") or []) == ["human_confirm"], j3.get("next"))
            check("B15 T3 wrote nothing yet", j3.get("difficulty_count") == 0, j3.get("difficulty_count"))
            check("B16 T3 has operation id", bool(op), op)

            st, j4 = turn(c, "resume", tid, confirm_action="CONFIRM")
            result["t4"] = j4
            check("B17 T4 created one record", j4.get("created") is True and j4.get("difficulty_count") == 1, j4.get("difficulty_count"))
            check("B18 T4 same operation id", j4.get("operation_id") == op, (op, j4.get("operation_id")))

            mine = c.get("/api/my/records", headers=SA).json()
            result["my_records_before"] = mine
            check("B19 student sees own record", mine.get("count") == 1, mine.get("count"))
            check("B20 no teacher feedback yet", mine["records"][0].get("teacher_feedback") is None)
            check("B21 status stays student_reported", mine["records"][0].get("status") == "student_reported")
            rid = mine["records"][0]["record_id"]
            run_id = mine.get("training_run_id")

            tv = c.get("/api/teacher/difficulties", params={"class_id": "C1-SYN"}, headers=TE).json()
            result["teacher_before"] = tv
            rec = [r for r in tv["records"] if r["record_id"] == rid][0]
            check("B22 teacher view shows record", tv.get("count") >= 1, tv.get("count"))
            check("B23 teacher view: no verification yet", rec.get("has_teacher_verification") is False)

            vr = c.post("/api/teacher/verify_difficulty", headers=TE, json={
                "operation_id": "OP-R9-DEMO-V1", "record_id": rid,
                "training_run_id": run_id, "class_id": "C1-SYN",
                "verdict": "teacher_verified", "comment": "课堂现场确认（合成演示）"})
            result["verify"] = {"status": vr.status_code, "body": vr.json()}
            check("B24 teacher verify 200", vr.status_code == 200, vr.status_code)

            mine2 = c.get("/api/my/records", headers=SA).json()
            result["my_records_after"] = mine2
            fb = mine2["records"][0].get("teacher_feedback")
            check("B25 student now sees teacher feedback", bool(fb) and fb.get("verdict") == "teacher_verified", fb)
            check("B26 self-report status never flips", mine2["records"][0].get("status") == "student_reported")

            mine_b = c.get("/api/my/records", headers=SB).json()
            result["my_records_student_b"] = mine_b
            check("B27 student B sees a different run", mine_b.get("training_run_id") != run_id, (mine_b.get("training_run_id"), run_id))
            check("B28 student B has no records of A", mine_b.get("count") == 0, mine_b.get("count"))
            qb = c.get("/api/teacher/difficulties", params={"class_id": "C1-SYN"}, headers=SB)
            check("B29 student cannot read teacher view", qb.status_code == 403, qb.status_code)
            qc = c.get("/api/teacher/difficulties", params={"class_id": "C2-SYN"}, headers=TE)
            check("B30 teacher cannot read other class", qc.status_code == 403, qc.status_code)

            st, j5 = turn(c, "turn", tid, message="现在还有焦味，帮我上报")
            result["t5"] = j5
            adv = str(j5.get("safety_advisory") or "")
            check("B31 T5 escalates to stop advisory", "停止操作" in adv, adv[:120])
            check("B32 T5 does not claim auto-notification", ("不会自动通知" in adv) or ("不代表系统已" in adv), adv[:120])
            check("B33 T5 waits for confirmation", list(j5.get("next") or []) == ["human_confirm"], j5.get("next"))
            iv = j5.get("interrupt_value") or {}
            check("B34 T5 write kind anomaly", iv.get("write_kind") == "anomaly", iv.get("write_kind"))
            check("B35 T5 category safety", iv.get("category") == "SAFETY", iv.get("category"))
            check("B36 T5 severity floor >= 2", int(iv.get("severity") or 0) >= 2, iv.get("severity"))

            st, j6 = turn(c, "resume", tid, confirm_action="CONFIRM")
            result["t6"] = j6
            check("B37 T6 anomaly written after confirm", (j6.get("anomaly_report_count") or 0) >= 1, j6.get("anomaly_report_count"))

            q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"}, headers=TE).json()
            result["queue"] = q
            top = (q.get("queue") or q.get("records") or [{}])[0]
            check("B38 queue top is the safety report", top.get("category") == "SAFETY", top.get("category"))
            check("B39 queue status stays student_reported", top.get("status") == "student_reported", top.get("status"))
            check("B40 queue has no plaintext student id", "U-SYN-A" not in json.dumps(q))

    # ---------------- Trace privacy of the real-model server ----------------
    trace_path = os.path.join(tmp, "real", "trace.jsonl")
    if os.path.exists(trace_path):
        with open(trace_path, "r", encoding="utf-8") as fh:
            blob = fh.read()
        lines = [ln for ln in blob.splitlines() if ln.strip()]
        result["trace_privacy"] = {
            "path": trace_path,
            "lines": len(lines),
            "plaintext_user_id_present": ("U-SYN-A" in blob),
            "user_hash_present": ("user_hash" in blob),
            "sk_fragment_present": ("sk-" in blob),
            "bytes": len(blob.encode("utf-8")),
        }
        check("D1 trace has events", len(lines) > 0, len(lines))
        check("D2 trace has no plaintext student id", "U-SYN-A" not in blob)
        check("D3 trace carries user_hash", "user_hash" in blob)
        check("D4 trace has no key fragment", "sk-" not in blob)

    # ---------------- Server C: broken real endpoint -> honest degradation ----------------
    if cred and not a.skip_real:
        def rf_bad():
            return make_real_router(cred, base_url="http://127.0.0.1:9/", model=a.model)

        app_c = make_app(tmp, "bad", router_factory=rf_bad, use_rag=False)
        srv_c, base_c = serve(app_c)
        servers.append(srv_c)
        with httpx.Client(base_url=base_c, timeout=180) as c:
            st, jb = turn(c, "start", "R9-BAD-1", message="今天要做什么")
            result["degraded_turn"] = jb
            check("C1 degraded turn still http 200", st == 200, st)
            check("C2 degraded reported in response", jb.get("router_degraded") is True, jb.get("router_degraded"))
            check("C3 degraded message is honest", "降级" in str(jb.get("answer")), str(jb.get("answer"))[:150])
            check("C4 no write on degraded turn", (jb.get("difficulty_count") or 0) == 0)

    for s in servers:
        try:
            s.shutdown()
            s.server_close()
        except Exception:
            pass

    total = len(CHECKS)
    passed = len([x for x in CHECKS if x["ok"]])
    result["checks"] = CHECKS
    result["summary"] = {"total": total, "passed": passed, "failed": total - passed}
    result["note"] = (
        "Real loopback HTTP against a real V2Application. Server B calls a real "
        "deepseek-flash endpoint when a credential file is given; server A is the "
        "explicit local substitute; server C proves the honest degraded path. "
        "SQLite/SqliteSaver remain local substitutes - this is NOT a PostgreSQL run.")

    os.makedirs(OUT_DIR, exist_ok=True)
    out = os.path.join(OUT_DIR, "round9-flow-result.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print("SUMMARY %d/%d passed" % (passed, total))
    print("RESULT_FILE=" + out)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
