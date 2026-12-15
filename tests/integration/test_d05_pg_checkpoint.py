# -*- coding: utf-8 -*-
"""Agent A / V2-D05 item 4: REAL PostgreSQL PostgresSaver checkpoint evidence.

Proves: interrupt -> checkpoint row in PostgreSQL -> resume across a NEW
connection (in-process) AND across a NEW OS process (scripts/agent_turn.py),
using V2_PG_CKPT_DSN only for the checkpoint store.

Run:
  V2_D05_PG=1 .venv/Scripts/python.exe -m pytest \
      tests/integration/test_d05_pg_checkpoint.py -v -o addopts="" -s
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import d05_pg_env as E  # noqa: E402
from src.persistence import migrate as MIG  # noqa: E402

GATE = os.environ.get("V2_D05_PG", "0") == "1"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not GATE, reason="NOT PERFORMED: V2_D05_PG!=1 (SQLite checkpoints are NOT PG evidence)"),
]


def _log(label, value):
    print("\n[EVIDENCE] %s = %s" % (label, value), flush=True)


@pytest.fixture(scope="module")
def pg():
    """One REAL UTF8 PG DB for core+business+checkpoint (same physical DB)."""
    name = "v2_d05_ckpt_" + os.environ.get("V2_D05_RUN", "run")
    info = E.create_db(name)
    core = E.sa(E.dsn(name))       # SQLAlchemy form for core/biz
    ckpt = E.dsn(name)             # plain libpq for PostgresSaver
    MIG.upgrade("core", core)
    MIG.upgrade("business", core)
    env = dict(os.environ)
    env.update({
        "V2_PG_CORE_DSN": core,
        "V2_PG_BIZ_DSN": core,
        "V2_PG_CKPT_DSN": ckpt,
        "V2_RAG_SOURCE": "none",
        "V2_D05_PG": "1",
    })
    yield {"name": name, "core": core, "ckpt": ckpt, "env": env}
    E.drop_db(name)


def _ckpt_rows(ckpt, thread_id):
    import psycopg
    with psycopg.connect(ckpt) as c:
        rows = c.execute(
            "select thread_id, checkpoint_ns from checkpoints where thread_id = %s",
            (thread_id,)).fetchall()
        return [tuple(x.decode() if isinstance(x, bytes) else x for x in r) for r in rows]


def test_D05_C1_interrupt_checkpoint_resume_same_process_new_connection(pg, monkeypatch):
    """run(start) -> interrupt -> PG checkpoint row -> run(resume) succeeds."""
    for k in ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN", "V2_RAG_SOURCE"):
        monkeypatch.setenv(k, pg["env"][k])
    from src.agent.runner import run
    tid = "D05-CKPT-INPROC"
    out1 = run("start", "unused.db", "unused.ckpt", tid,
               message="第二步还不会，帮我记录", rag_source="none")
    _log("start_next", out1["next"])
    _log("start_operation_id", out1["operation_id"])
    assert out1["next"] == ["human_confirm"]
    assert out1["operation_id"]

    rows = _ckpt_rows(pg["ckpt"], tid)
    _log("checkpoints_rows_for_thread", rows)
    assert len(rows) >= 1, "no checkpoint row in real PostgreSQL"

    # A brand-new run() call = brand-new checkpointer/connection in this process.
    out2 = run("resume", "unused.db", "unused.ckpt", tid,
               confirm_action="CONFIRM", rag_source="none")
    _log("resume_operation_id", out2["operation_id"])
    _log("resume_created", out2["created"])
    _log("resume_readback_found", out2["readback_found"])
    _log("resume_difficulty_count", out2["difficulty_count"])
    assert out2["operation_id"] == out1["operation_id"], "resume must reuse prepared op"
    assert out2["created"] is True and out2["readback_found"] is True
    assert out2["difficulty_count"] == out1["difficulty_count"] + 1


def test_D05_C2_interrupt_checkpoint_resume_across_two_processes(pg):
    """Process A starts+interrupts; Process B (fresh interpreter/connection) resumes."""
    env = dict(pg["env"])
    env["V2_PG_ITEST"] = "1"
    tid = "D05-CKPT-2PROC"
    base = [sys.executable, str(ROOT / "scripts" / "agent_turn.py"),
            "--biz-db", "unused.db", "--ckpt-db", "unused.ckpt",
            "--thread-id", tid, "--rag-source", "none"]

    def call(args):
        cp = subprocess.run(base + args, cwd=str(ROOT), env=env,
                            capture_output=True, text=True, timeout=180)
        lines = [ln for ln in cp.stdout.strip().splitlines() if ln.startswith("{")]
        _log("subprocess_rc", cp.returncode)
        assert cp.returncode == 0, (cp.stdout[-800:], cp.stderr[-1500:])
        assert lines, cp.stdout[-800:]
        return json.loads(lines[-1])

    r1 = call(["--mode", "start", "--message", "第二步还不会，帮我记录"])
    _log("procA_next", r1["next"])
    _log("procA_operation_id", r1["operation_id"])
    assert r1["next"] == ["human_confirm"]

    rows_between = _ckpt_rows(pg["ckpt"], tid)
    _log("checkpoints_rows_between_processes", rows_between)
    assert len(rows_between) >= 1

    r2 = call(["--mode", "resume", "--confirm-action", "CONFIRM"])
    _log("procB_operation_id", r2["operation_id"])
    _log("procB_created", r2["created"])
    _log("procB_readback_found", r2["readback_found"])
    assert r2["operation_id"] == r1["operation_id"]
    assert r2["created"] is True and r2["readback_found"] is True
    assert r2["difficulty_count"] == r1["difficulty_count"] + 1

    # PG is the ONLY checkpoint store: no local .ckpt SQLite file was created.
    leftovers = [p for p in Path(str(ROOT)).glob("*.ckpt*") if "unused" in p.name]
    _log("local_ckpt_files_created", [str(p.relative_to(ROOT)) for p in leftovers])
    assert not leftovers, "checkpoint must live in PG, not a local SQLite file"


def test_checkpoint_ttl_preserves_pending_and_removes_completed_data():
    """Use an isolated database because TTL cleanup applies to every thread."""
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    import psycopg
    from langgraph.graph import START, StateGraph
    from langgraph.types import Command, interrupt

    from src.agent.checkpointer import make_checkpointer, purge_expired_checkpoints

    name = "v2_ttl_" + uuid4().hex
    dsn = E.create_db(name)["dsn"]
    try:
        def confirm(state):
            return {"answer": interrupt(state["question"])}

        builder = StateGraph(dict)
        builder.add_node("confirm", confirm)
        builder.add_edge(START, "confirm")
        pending = {"configurable": {"thread_id": "pending"}}
        done = {"configurable": {"thread_id": "done"}}
        with make_checkpointer(dsn) as saver:
            graph = builder.compile(checkpointer=saver)
            for config in (pending, done):
                graph.invoke({"question": "synthetic"}, config)
            graph.invoke(Command(resume="yes"), done)

        def completed_counts():
            with psycopg.connect(dsn) as conn:
                return conn.execute("""
                    SELECT (SELECT count(*) FROM checkpoints WHERE thread_id = 'done'),
                           (SELECT count(*) FROM checkpoint_writes WHERE thread_id = 'done'),
                           (SELECT count(*) FROM checkpoint_blobs WHERE thread_id = 'done')
                """).fetchone()

        assert all(completed_counts())
        future = datetime.now(timezone.utc) + timedelta(days=2)
        report = purge_expired_checkpoints(dsn, ttl_seconds=3600, now=future)
        assert report == {"purged_threads": 1, "protected_pending": 1, "remaining_threads": 1}
        assert completed_counts() == (0, 0, 0)
        assert purge_expired_checkpoints(dsn, ttl_seconds=3600, now=future)["purged_threads"] == 0
        with make_checkpointer(dsn) as saver:
            graph = builder.compile(checkpointer=saver)
            assert graph.invoke(Command(resume="yes"), pending) == {"answer": "yes"}
    finally:
        E.drop_db(name)
