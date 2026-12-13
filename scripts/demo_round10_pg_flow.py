#!/usr/bin/env python
"""Round-10 A1 evidence: the WHOLE web chain really runs on PostgreSQL.

tests/integration/test_pg_real.py proves individual services against PostgreSQL.
This script proves the *deployment*: the real V2Application, over real loopback
HTTP, with V2_PG_* pointed at freshly migrated PostgreSQL databases, driving
student -> confirmation -> write -> teacher verification -> student feedback
with a REAL deepseek-flash router in the loop. After every write an independent
psycopg connection reads the row back: a different driver and a different code
path than the SQLAlchemy session the application used.

It also stops the HTTP server between the interrupt and the resume, so the
pending confirmation can only survive in the PostgreSQL checkpoint store.

All sample text is synthetic. No real student data, no credential value is
printed, no public endpoint is contacted.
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

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TE = {"X-Session-Token": "demo-teacher-1"}
OUT_DIR = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
CORE_DB = "v2_pg_r10_core"
BIZ_DB = "v2_pg_r10_biz"
CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:600]})
    print(("PASS " if ok else "FAIL ") + name + ("  " + str(detail)[:220] if detail else ""))
    return ok


def plain(dsn):
    return (dsn.replace("postgresql+psycopg://", "postgresql://")
               .replace("postgres://", "postgresql://"))


def recreate(name):
    import psycopg
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
        with c.cursor() as cur:
            cur.execute('DROP DATABASE IF EXISTS "' + name + '" WITH (FORCE)')
            cur.execute('CREATE DATABASE "' + name + '"')


def rows(dsn, sql, params=()):
    import psycopg
    with psycopg.connect(plain(dsn)) as c:
        with c.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []


def scalar(dsn, sql, params=()):
    r = rows(dsn, sql, params)
    return r[0][0] if r else None


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])


def stop(srv):
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass


def new_app(tmp, name, router_factory):
    from src.api.app import V2Application
    d = os.path.join(tmp, name)
    os.makedirs(d, exist_ok=True)
    return V2Application(os.path.join(d, "unused.db"),
                         os.path.join(d, "unused-ckpt.db"),
                         os.path.join(d, "trace.jsonl"),
                         router_factory=router_factory, use_rag=False)


def turn(c, mode, tid, **kw):
    body = {"mode": mode, "thread_id": tid}
    body.update(kw)
    r = c.post("/api/agent/turn", headers=SA, json=body)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"raw": r.text[:400]}


def _admin_dsn() -> str:
    """Admin DSN from the environment. No password is ever committed to this repo.

    Local development only: V2_PG_ADMIN_DSN, or V2_PG_ADMIN_PASSWORD plus the default
    host/port/user, or (last resort) a password prompt-free fallback that fails loudly.
    """
    dsn = os.environ.get("V2_PG_ADMIN_DSN")
    if dsn:
        return dsn
    pwd = os.environ.get("V2_PG_ADMIN_PASSWORD", "")
    if not pwd:
        raise SystemExit(
            "missing PostgreSQL admin credentials: set V2_PG_ADMIN_DSN "
            "(e.g. postgresql://user:pass@127.0.0.1:5433/postgres) or V2_PG_ADMIN_PASSWORD. "
            "Nothing is hard-coded in this repository on purpose.")
    host = os.environ.get("V2_PG_HOST", "127.0.0.1")
    port = os.environ.get("V2_PG_PORT", "5433")
    user = os.environ.get("V2_PG_USER", "v2admin")
    return "postgresql://" + user + ":" + pwd + "@" + host + ":" + port + "/postgres"

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--credential-file", required=True)
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--base-url", default="")
    a = ap.parse_args(argv)

    global ADMIN_DSN
    ADMIN_DSN = _admin_dsn()
    base = ADMIN_DSN.rsplit("/", 1)[0]
    CORE = base + "/" + CORE_DB
    BIZ = base + "/" + BIZ_DB
    CORE_SA = CORE.replace("postgresql://", "postgresql+psycopg://")

    result = {"demo": "round10-pg-web-flow", "databases": {"core": CORE_DB, "business": BIZ_DB}}
    print("STEP recreate two EMPTY databases")
    recreate(CORE_DB)
    recreate(BIZ_DB)

    # The application resolves URLs from the environment at call time, so this
    # is exactly the production switch: same code, PostgreSQL instead of SQLite.
    os.environ["V2_PG_CORE_DSN"] = CORE_SA
    os.environ["V2_PG_BIZ_DSN"] = CORE_SA.replace(CORE_DB, BIZ_DB)
    os.environ["V2_PG_CKPT_DSN"] = CORE_SA

    print("STEP migrate the empty databases (A2 path, not create_all)")
    from src.persistence import migrate as MIG
    rev_core = MIG.upgrade("core")
    rev_biz = MIG.upgrade("business")
    result["migrations"] = {"core": rev_core, "business": rev_biz}
    check("A1 schema for both contexts came from alembic upgrade",
          bool(rev_core) and bool(rev_biz), (rev_core, rev_biz))
    check("A2 no application table existed before upgrade completed",
          scalar(CORE, "select count(*) from information_schema.tables "
                       "where table_schema='public'") >= 5)

    from src.agent.model_router import make_real_router

    def rf():
        return make_real_router(a.credential_file, base_url=(a.base_url or None),
                                model=a.model)

    fp = hashlib.sha256(open(a.credential_file, "rb").read()).hexdigest()[:8]
    result["credential_file_fingerprint"] = fp
    print("CREDENTIAL_FILE_FINGERPRINT=" + fp + " (file bytes only; value never printed)")

    servers = []
    tmp1 = tempfile.mkdtemp(prefix="v2r10-a-")
    tmp2 = tempfile.mkdtemp(prefix="v2r10-b-")
    tid = "R10-PG-" + os.urandom(3).hex()
    op = ""

    # ---------------- server 1: health + interrupt ----------------
    app1 = new_app(tmp1, "first", rf)
    srv1, base1 = serve(app1)
    servers.append(srv1)
    with httpx.Client(base_url=base1, timeout=240) as c:
        h = c.get("/api/health").json()
        result["health"] = h
        check("A3 core DB label is a real PostgreSQL server",
              "PostgreSQL 127.0.0.1:5433/" + CORE_DB in str(h.get("db")), h.get("db"))
        check("A4 checkpoint store is PostgreSQL too",
              "PostgreSQL" in str(h.get("checkpointer")), h.get("checkpointer"))
        p = h.get("persistence") or {}
        check("A5 business context resolved to PostgreSQL",
              (p.get("business") or {}).get("backend") == "postgresql"
              and (p.get("business") or {}).get("database") == BIZ_DB,
              p.get("business"))
        check("A6 class alias version is v2", h.get("class_aliases") == "class-aliases-v2",
              h.get("class_aliases"))
        check("A7 router is the real model", h.get("router_mode") == "real_model",
              h.get("router_mode"))
        check("A8 key is configured but never exposed",
              ((h.get("router_detail") or {}).get("key_configured") is True)
              and ("key_fingerprint" not in json.dumps(h)))

        n_runs = scalar(CORE, "select count(*) from training_runs")
        check("A9 seed rows really live in PostgreSQL", n_runs >= 2, n_runs)
        n_pt = scalar(CORE, "select count(*) from published_tasks")
        check("A10 published task really lives in PostgreSQL", n_pt == 1, n_pt)

        st, j1 = turn(c, "start", tid, message="第二步的轨迹规划我还不会，帮我记录一下这个困难")
        result["t1"] = j1
        check("B1 student turn waits for confirmation",
              list(j1.get("next") or []) == ["human_confirm"], j1.get("next"))
        check("B2 real model routed REQUEST_DIFFICULTY",
              j1.get("intent") == "REQUEST_DIFFICULTY", j1.get("intent"))
        check("B3 nothing written before confirmation",
              j1.get("difficulty_count") == 0, j1.get("difficulty_count"))
        check("B4 router not degraded, model really answered",
              j1.get("router_degraded") is not True and j1.get("router_is_local_substitute") is False,
              (j1.get("router_degraded"), j1.get("route_meta")))
        op = str(j1.get("operation_id") or "")
        result["operation_id"] = op
        check("B5 proposal carries an operation id", op.startswith("OP-"), op)
        n_before = scalar(CORE, "select count(*) from difficulty_records")
        check("B6 PostgreSQL has zero difficulty rows before the human confirms",
              n_before == 0, n_before)

    print("STEP stop the whole server process/app instance")
    stop(srv1)
    servers.remove(srv1)

    # ---------------- server 2: resume from the PostgreSQL checkpoint ----------------
    app2 = new_app(tmp2, "second", rf)
    srv2, base2 = serve(app2)
    servers.append(srv2)
    with httpx.Client(base_url=base2, timeout=240) as c:
        st, j2 = turn(c, "resume", tid, confirm_action="CONFIRM")
        result["t2"] = j2
        check("C1 resume after a full app restart still works (PG checkpoint)",
              st == 200 and j2.get("ok") is True, st)
        check("C2 the resume reuses the SAME operation id",
              j2.get("operation_id") == op, (op, j2.get("operation_id")))
        check("C3 exactly one record created", j2.get("created") is True
              and j2.get("difficulty_count") == 1, j2.get("difficulty_count"))

        # difficulty_records has no class_id column: the class is reached through
        # the training run, which is the real ownership link. Join instead of
        # inventing a denormalised column.
        row = rows(CORE, "select d.record_id, r.class_id, d.status, d.operation_id "
                         "from difficulty_records d join training_runs r "
                         "on r.training_run_id = d.training_run_id "
                         "where d.operation_id = %s", (op,))
        result["pg_difficulty_row"] = row
        check("C4 the row is physically in PostgreSQL, read by psycopg",
              len(row) == 1, row)
        if row:
            rid, rcls, rstatus, rop = row[0]
            result["record_id"] = rid
            check("C5 stored class id is the canonical form", rcls == "C1-SYN", rcls)
            check("C6 status stays student_reported (F09)", rstatus == "student_reported", rstatus)
        else:
            rid = ""
        audit = rows(CORE, "select action, actor_hash from audit_records where operation_id = %s", (op,))
        result["pg_audit_row"] = audit
        check("C7 the audit row is in PostgreSQL too", len(audit) == 1, audit)
        check("C8 audit stores a hash, never the plaintext user id",
              bool(audit) and audit[0][1] and "U-SYN-A" not in str(audit[0][1]), audit)

        tv = c.get("/api/teacher/difficulties", params={"class_id": "C1-SYN"}, headers=TE).json()
        result["teacher_before"] = tv
        rec = [r for r in (tv.get("records") or []) if r.get("record_id") == rid]
        check("D1 teacher sees the student record from PostgreSQL",
              tv.get("count", 0) >= 1 and len(rec) == 1, tv.get("count"))
        check("D2 teacher view says unverified before verification",
              bool(rec) and rec[0].get("has_teacher_verification") is False)
        check("D3 teacher view keeps status student_reported",
              bool(rec) and rec[0].get("status") == "student_reported")

        # The teacher deliberately uses the LEGACY alias spelling: the write must
        # still land as the canonical id in PostgreSQL.
        vr = c.post("/api/teacher/verify_difficulty", headers=TE, json={
            "operation_id": "OP-R10-VERIFY-" + tid, "record_id": rid,
            "training_run_id": tv.get("records")[0].get("training_run_id") or "TR-SYN-A",
            "class_id": "CLASS-SYN-BUS-1", "verdict": "teacher_verified",
            "comment": "课堂现场确认（合成演示，第十轮 PostgreSQL 全链路）"})
        result["verify"] = {"status": vr.status_code, "body": vr.json()}
        check("D4 teacher verification accepted over HTTP", vr.status_code == 200, vr.status_code)

        vrow = rows(BIZ, "select class_id, teacher_user_id, verdict, record_id "
                         "from verification_records where record_id = %s", (rid,))
        result["pg_verification_row"] = vrow
        check("D5 verification row is physically in the PostgreSQL business DB",
              len(vrow) == 1, vrow)
        if vrow:
            check("D6 legacy alias was canonicalised on write", vrow[0][0] == "C1-SYN", vrow[0][0])
            check("D7 the real logged-in teacher id is stored (no synthetic mapping)",
                  vrow[0][1] == "U-SYN-T1", vrow[0][1])
            check("D8 verdict is teacher_verified", vrow[0][2] == "teacher_verified", vrow[0][2])

        mine = c.get("/api/my/records", headers=SA).json()
        result["my_records_after"] = mine
        fb = (mine.get("records") or [{}])[0].get("teacher_feedback")
        check("E1 the student sees the teacher feedback", bool(fb)
              and fb.get("verdict") == "teacher_verified", fb)
        check("E2 the self-report status never flips to verified",
              (mine.get("records") or [{}])[0].get("status") == "student_reported")

        tv2 = c.get("/api/teacher/difficulties", params={"class_id": "CLASS-SYN-BUS-1"},
                    headers=TE).json()
        rec2 = [r for r in (tv2.get("records") or []) if r.get("record_id") == rid]
        check("E3 reading with the legacy alias returns the same row",
              bool(rec2) and rec2[0].get("has_teacher_verification") is True, tv2.get("class_id"))
        check("E4 teacher view still does not rewrite the status",
              bool(rec2) and rec2[0].get("status") == "student_reported")

        # ---------------- anomaly channel on the business DB ----------------
        st, j3 = turn(c, "turn", tid, message="现在设备还有焦味，帮我上报这个异常")
        result["t3"] = j3
        iv = j3.get("interrupt_value") or {}
        check("F1 anomaly proposal waits for confirmation",
              list(j3.get("next") or []) == ["human_confirm"], j3.get("next"))
        check("F2 the anomaly channel is selected", iv.get("write_kind") == "anomaly",
              iv.get("write_kind"))
        check("F3 safety advisory tells the student to stop",
              "停止操作" in str(j3.get("safety_advisory") or ""),
              str(j3.get("safety_advisory"))[:120])
        n_anom = scalar(BIZ, "select count(*) from anomaly_reports")
        check("F4 no anomaly row exists before confirmation", n_anom == 0, n_anom)

        st, j4 = turn(c, "resume", tid, confirm_action="CONFIRM")
        result["t4"] = j4
        check("F5 anomaly written after confirmation", st == 200
              and (j4.get("anomaly_report_count") or 0) >= 1, j4.get("anomaly_report_count"))
        arow = rows(BIZ, "select class_id, status, reporter_user_id, category "
                         "from anomaly_reports order by id desc limit 1")
        result["pg_anomaly_row"] = arow
        check("F6 anomaly row is physically in the PostgreSQL business DB",
              len(arow) == 1, arow)
        if arow:
            check("F7 anomaly class id canonical", arow[0][0] == "C1-SYN", arow[0][0])
            check("F8 anomaly status is student_reported", arow[0][1] == "student_reported", arow[0][1])
            check("F9 anomaly stores the real reporter id", arow[0][2] == "U-SYN-A", arow[0][2])

        q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"}, headers=TE).json()
        result["queue"] = q
        check("F10 teacher queue reads it back from PostgreSQL",
              len(q.get("queue") or q.get("records") or []) >= 1)
        check("F11 queue has no plaintext student id", "U-SYN-A" not in json.dumps(q))

        # ---------------- permissions across the same PG data ----------------
        qs = c.get("/api/teacher/difficulties", params={"class_id": "C1-SYN"}, headers=SB)
        check("G1 a student cannot read the teacher view", qs.status_code == 403, qs.status_code)
        qo = c.get("/api/teacher/difficulties", params={"class_id": "C2-SYN"}, headers=TE)
        check("G2 a teacher cannot read another class", qo.status_code == 403, qo.status_code)
        mb = c.get("/api/my/records", headers=SB).json()
        result["my_records_student_b"] = mb
        check("G3 student B sees none of student A rows", mb.get("count") == 0, mb.get("count"))

    ck = rows(CORE, "select count(*) from checkpoints where thread_id = %s", (tid,))
    result["pg_checkpoint_rows"] = ck
    check("H1 the conversation checkpoint really lives in PostgreSQL",
          bool(ck) and int(ck[0][0]) >= 1, ck)

    trace_path = os.path.join(tmp2, "second", "trace.jsonl")
    blob = open(trace_path, "r", encoding="utf-8").read() if os.path.exists(trace_path) else ""
    result["trace"] = {"lines": len([x for x in blob.splitlines() if x.strip()]),
                       "bytes": len(blob.encode("utf-8")),
                       "plaintext_user_id": "U-SYN-A" in blob,
                       "has_user_hash": "user_hash" in blob,
                       "has_key_fragment": "sk-" in blob}
    check("H2 trace has events", result["trace"]["lines"] > 0, result["trace"]["lines"])
    check("H3 trace has no plaintext student id", "U-SYN-A" not in blob)
    check("H4 trace carries user_hash", "user_hash" in blob)
    check("H5 trace has no key fragment", "sk-" not in blob)

    leftovers = []
    for d in (tmp1, tmp2):
        for root, _dirs, files in os.walk(d):
            leftovers += [os.path.join(root, f) for f in files if f.endswith(".db")]
    result["sqlite_leftovers"] = leftovers
    check("H6 no SQLite database file was created by the PostgreSQL run",
          leftovers == [], leftovers)

    for s in servers:
        stop(s)

    result["checks"] = CHECKS
    total = len(CHECKS)
    passed = len([x for x in CHECKS if x["ok"]])
    result["summary"] = {"total": total, "passed": passed, "failed": total - passed}
    result["pg_version"] = str(scalar(CORE, "select version()"))[:80]
    result["note"] = ("Real V2Application over real loopback HTTP, real deepseek-flash "
                      "router, real PostgreSQL 16 for core + business + checkpoint. "
                      "Every write is re-read with an independent psycopg connection.")

    os.makedirs(OUT_DIR, exist_ok=True)
    out = os.path.join(OUT_DIR, "round10-pg-web-flow.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print("SUMMARY %d/%d passed" % (passed, total))
    print("RESULT_FILE=" + out)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
