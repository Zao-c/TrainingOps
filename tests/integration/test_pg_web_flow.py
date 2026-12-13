"""REAL PostgreSQL HTTP business-flow tests (Round 10 / A5).

Why this file exists
--------------------
`tests/integration/test_pg_real.py` proves individual *services* against
PostgreSQL. That is not the same claim as "the deployed web application runs on
PostgreSQL": the URL resolution, the checkpoint store, the API layer and the
two bounded contexts could each be wired differently. These tests therefore
build a REAL `V2Application` with only `V2_PG_*` environment variables changed
(exactly the production switch), serve it over REAL loopback HTTP and then read
every write back with an INDEPENDENT psycopg connection - a different driver and
a different code path than the SQLAlchemy session the app used.

Ground rules
------------
* Every test creates its own throwaway PostgreSQL database pair from
  `V2_PG_MIG_DSN`; the shared `v2_pg_itest` fixtures are never touched.
* The whole module is SKIPPED unless `V2_PG_MIG_DSN` is set, with an explicit
  "NOT PERFORMED" reason: a SQLite run can never be presented as PG evidence.
* The router is the deterministic local substitute. The real-model run over the
  same PostgreSQL stack is `scripts/demo_round10_pg_flow.py` (paid API calls do
  not belong in a test suite). Both are recorded in the evidence document.
* All text is synthetic; no credential value is ever printed.

Environment:
    V2_PG_MIG_DSN=postgresql://user:pw@127.0.0.1:5433/postgres
    V2_PG_WEB_TEMPLATE=v2_pg_web_r10

Run:
    .venv/Scripts/python.exe -m pytest tests/integration/test_pg_web_flow.py -q -o addopts=""
"""
import json
import os
import threading

import pytest

ADMIN_DSN = os.environ.get("V2_PG_MIG_DSN", "")
TEMPLATE = os.environ.get("V2_PG_WEB_TEMPLATE", "v2_pg_web_r10")

skip_reason = ("real PostgreSQL web-flow gated: V2_PG_MIG_DSN not set "
               "-> NOT PERFORMED (SQLite results are NOT PostgreSQL evidence)")

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not ADMIN_DSN, reason=skip_reason)]

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TE = {"X-Session-Token": "demo-teacher-1"}


# ---------------------------------------------------------------------------
# scratch PostgreSQL databases + real HTTP server
# ---------------------------------------------------------------------------
def _plain(url):
    return (url.replace("postgresql+psycopg://", "postgresql://")
               .replace("postgres://", "postgresql://"))


def _admin_exec(sql):
    psycopg = pytest.importorskip("psycopg")
    # psycopg only understands the plain libpq scheme: strip SQLAlchemy's
    # "+psycopg" driver suffix, otherwise conninfo parsing fails with
    # 'missing "=" after ...'. V2_PG_MIG_DSN may legitimately carry either form.
    with psycopg.connect(_plain(ADMIN_DSN), autocommit=True) as c:
        cur = c.execute(sql)
        return cur.fetchall() if cur.description else []


def _rows(url, sql, params=()):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(_plain(url)) as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else []


def _scalar(url, sql, params=()):
    r = _rows(url, sql, params)
    return r[0][0] if r else None


def _fresh_db(name):
    _admin_exec('DROP DATABASE IF EXISTS "' + name + '" WITH (FORCE)')
    _admin_exec('CREATE DATABASE "' + name + '"')
    return _plain(ADMIN_DSN).rsplit("/", 1)[0] + "/" + name


@pytest.fixture()
def pg(tmp_path, monkeypatch):
    """One core+business PostgreSQL pair, wired in through the env switch only."""
    core = _fresh_db(TEMPLATE + "_core")
    biz = _fresh_db(TEMPLATE + "_biz")
    monkeypatch.setenv("V2_PG_CORE_DSN", core.replace("postgresql://", "postgresql+psycopg://"))
    monkeypatch.setenv("V2_PG_BIZ_DSN", biz.replace("postgresql://", "postgresql+psycopg://"))
    monkeypatch.setenv("V2_PG_CKPT_DSN", core)
    return {"core": core, "biz": biz, "tmp": str(tmp_path)}


@pytest.fixture()
def server(pg):
    from src.api.app import V2Application, make_server
    app = V2Application(os.path.join(pg["tmp"], "unused.db"),
                        os.path.join(pg["tmp"], "unused-ckpt.db"),
                        os.path.join(pg["tmp"], "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield {"app": app, "base": "http://127.0.0.1:%d" % srv.server_address[1], "pg": pg}
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture()
def client(server):
    httpx = pytest.importorskip("httpx")
    with httpx.Client(base_url=server["base"], timeout=60) as c:
        yield c


def _turn(c, mode, tid, **kw):
    body = {"mode": mode, "thread_id": tid}
    body.update(kw)
    r = c.post("/api/agent/turn", headers=SA, json=body)
    return r.status_code, r.json()


def _report(c, tid="T-PG-1", msg="第二步的轨迹规划我还不会，帮我记录"):
    st, j = _turn(c, "start", tid, message=msg)
    assert st == 200, j
    return j


# ---------------------------------------------------------------------------
# W1 - the whole student/teacher loop on PostgreSQL
# ---------------------------------------------------------------------------
def test_W1_full_chain_runs_on_postgresql(client, server):
    pg = server["pg"]
    h = client.get("/api/health").json()
    assert "PostgreSQL" in h["db"] and "PostgreSQL" in h["checkpointer"], h
    assert h["persistence"]["business"]["backend"] == "postgresql"
    assert h["class_aliases"] == "class-aliases-v2"
    # seed rows are physically in PostgreSQL, not in a stray SQLite file
    assert _scalar(pg["core"], "select count(*) from training_runs") >= 2
    assert _scalar(pg["core"], "select count(*) from published_tasks") == 1

    j1 = _report(client)
    assert j1["next"] == ["human_confirm"] and j1["difficulty_count"] == 0
    op = j1["operation_id"]
    assert _scalar(pg["core"], "select count(*) from difficulty_records") == 0

    st, j2 = _turn(client, "resume", "T-PG-1", confirm_action="CONFIRM")
    assert st == 200 and j2["created"] is True and j2["operation_id"] == op
    rows = _rows(pg["core"],
                 "select d.record_id, r.class_id, d.status from difficulty_records d "
                 "join training_runs r on r.training_run_id = d.training_run_id "
                 "where d.operation_id = %s", (op,))
    assert len(rows) == 1, rows
    rid, cls, status = rows[0]
    assert cls == "C1-SYN" and status == "student_reported"
    assert _scalar(pg["core"], "select count(*) from audit_records "
                               "where operation_id = %s", (op,)) == 1

    tv = client.get("/api/teacher/difficulties", params={"class_id": "C1-SYN"},
                    headers=TE).json()
    rec = [r for r in tv["records"] if r["record_id"] == rid]
    assert len(rec) == 1 and rec[0]["has_teacher_verification"] is False

    vr = client.post("/api/teacher/verify_difficulty", headers=TE, json={
        "operation_id": "OP-W1-VERIFY", "record_id": rid,
        "training_run_id": "TR-SYN-A", "class_id": "C1-SYN",
        "verdict": "teacher_verified", "comment": "合成演示核验"})
    assert vr.status_code == 200, vr.text
    vrows = _rows(pg["biz"], "select class_id, teacher_user_id, verdict "
                             "from verification_records where record_id = %s", (rid,))
    assert vrows == [("C1-SYN", "U-SYN-T1", "teacher_verified")], vrows

    mine = client.get("/api/my/records", headers=SA).json()
    assert mine["records"][0]["teacher_feedback"]["verdict"] == "teacher_verified"
    assert mine["records"][0]["status"] == "student_reported"   # F09


# ---------------------------------------------------------------------------
# W2 - a cancelled confirmation must not touch PostgreSQL (F01)
# ---------------------------------------------------------------------------
def test_W2_cancel_writes_nothing_to_postgresql(client, server):
    pg = server["pg"]
    j1 = _report(client, tid="T-PG-2")
    assert j1["next"] == ["human_confirm"]
    st, j2 = _turn(client, "resume", "T-PG-2", confirm_action="CANCEL")
    assert st == 200 and j2.get("created") is not True
    assert _scalar(pg["core"], "select count(*) from difficulty_records") == 0
    assert _scalar(pg["core"], "select count(*) from audit_records") == 0


# ---------------------------------------------------------------------------
# W3 - a repeated confirmation is idempotent (F04)
# ---------------------------------------------------------------------------
def test_W3_repeated_confirm_is_idempotent_in_postgresql(client, server):
    pg = server["pg"]
    j1 = _report(client, tid="T-PG-3")
    op = j1["operation_id"]
    _turn(client, "resume", "T-PG-3", confirm_action="CONFIRM")
    st, j3 = _turn(client, "resume", "T-PG-3", confirm_action="CONFIRM")
    assert st == 200
    assert _scalar(pg["core"], "select count(*) from difficulty_records "
                               "where operation_id = %s", (op,)) == 1
    assert _scalar(pg["core"], "select count(*) from audit_records "
                               "where operation_id = %s", (op,)) == 1
    assert _scalar(pg["core"], "select count(*) from difficulty_records") == 1


# ---------------------------------------------------------------------------
# W4 - cross-user / cross-class reads are refused against the same PG rows
# ---------------------------------------------------------------------------
def test_W4_permissions_hold_on_postgresql(client, server):
    _report(client, tid="T-PG-4")
    _turn(client, "resume", "T-PG-4", confirm_action="CONFIRM")

    assert client.get("/api/teacher/difficulties",
                      params={"class_id": "C1-SYN"}, headers=SB).status_code == 403
    assert client.get("/api/teacher/difficulties",
                      params={"class_id": "C2-SYN"}, headers=TE).status_code == 403
    mb = client.get("/api/my/records", headers=SB).json()
    assert mb["count"] == 0 and mb["training_run_id"] != "TR-SYN-A"


# ---------------------------------------------------------------------------
# W5 - the pending confirmation survives a full application restart
# ---------------------------------------------------------------------------
def test_W5_checkpoint_survives_app_restart_on_postgresql(pg, tmp_path):
    from src.api.app import V2Application, make_server
    httpx = pytest.importorskip("httpx")

    def boot(name):
        app = V2Application(os.path.join(str(tmp_path), name + ".db"),
                            os.path.join(str(tmp_path), name + "-ckpt.db"),
                            os.path.join(str(tmp_path), name + ".jsonl"))
        srv = make_server(app, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, "http://127.0.0.1:%d" % srv.server_address[1]

    srv1, base1 = boot("first")
    try:
        with httpx.Client(base_url=base1, timeout=60) as c:
            j1 = _report(c, tid="T-PG-5")
            op = j1["operation_id"]
            assert j1["next"] == ["human_confirm"]
    finally:
        srv1.shutdown()
        srv1.server_close()

    # a brand-new process-level app instance, same PostgreSQL checkpoint store
    srv2, base2 = boot("second")
    try:
        with httpx.Client(base_url=base2, timeout=60) as c:
            st, j2 = _turn(c, "resume", "T-PG-5", confirm_action="CONFIRM")
            assert st == 200, j2
            assert j2["operation_id"] == op and j2["created"] is True
    finally:
        srv2.shutdown()
        srv2.server_close()

    assert _scalar(pg["core"], "select count(*) from difficulty_records") == 1
    assert _scalar(pg["core"], "select count(*) from checkpoints "
                               "where thread_id = 'T-PG-5'") >= 1


# ---------------------------------------------------------------------------
# W6 - a broken database must never be reported as success
# ---------------------------------------------------------------------------
def test_W6_broken_business_db_is_reported_as_failure(pg, tmp_path, monkeypatch):
    """A missing business database must fail loudly, never silently.

    The dangerous alternative is a silently created empty schema or a 200 with
    write_kind=None: the operator would believe the business context is live.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError
    from src.api.app import V2Application

    absent = pg["biz"].replace("postgresql://", "postgresql+psycopg://") \
                     .replace(pg["biz"].rsplit("/", 1)[1], "v2_pg_web_absent_db")
    monkeypatch.setenv("V2_PG_BIZ_DSN", absent)
    with pytest.raises((OperationalError, ProgrammingError)) as ei:
        V2Application(os.path.join(str(tmp_path), "x.db"),
                      os.path.join(str(tmp_path), "x-ckpt.db"),
                      os.path.join(str(tmp_path), "x.jsonl"))
    msg = str(ei.value)
    assert "v2_pg_web_absent_db" in msg and "does not exist" in msg, msg[:300]
    # and it did not quietly create the database it could not reach
    assert _admin_exec("select 1 from pg_database where datname = "
                       "'v2_pg_web_absent_db'") == []
