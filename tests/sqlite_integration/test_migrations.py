"""Schema versioning (Round 10 / A2) - runs on throwaway SQLite files.

These tests prove the migration MECHANISM (history/stamp/upgrade/downgrade/
describe) without needing a server. Real PostgreSQL execution is covered
separately in tests/integration/test_migrations_pg.py and must not be inferred
from this file.
"""
import os

import pytest
from sqlalchemy import create_engine, inspect, text

from src.persistence import migrate as MIG

# Tables that must exist after the baseline of each context. Used as a
# per-context probe instead of branching inside every assertion.
PROBE = {"core": "training_runs", "business": "anomaly_reports"}


def _sqlite(tmp_path, name):
    return "sqlite:///" + str(tmp_path / name).replace(os.sep, "/")


def _tables(url):
    eng = create_engine(url)
    try:
        return set(inspect(eng).get_table_names())
    finally:
        eng.dispose()


@pytest.mark.parametrize("kind", list(MIG.KINDS))
def test_histories_are_separate_and_never_empty(kind):
    """Each context keeps its own revision chain; they are not interleaved."""
    hist = MIG.history(kind)
    assert hist, "no revision script found for %r" % kind
    assert hist[0]["revision"] and hist[0]["doc"]
    other = "business" if kind == "core" else "core"
    # The two chains must not share a revision id - that is precisely what
    # makes a single shared alembic_version table unsafe.
    assert hist[0]["revision"] != MIG.history(other)[0]["revision"]


@pytest.mark.parametrize("kind", list(MIG.KINDS))
def test_upgrade_then_downgrade_round_trip(kind, tmp_path):
    url = _sqlite(tmp_path, kind + ".db")
    assert MIG.current_revision(kind, url) is None

    rev = MIG.upgrade(kind, url)
    assert rev == MIG.history(kind)[0]["revision"]
    tables = _tables(url)
    assert MIG.VERSION_TABLE[kind] in tables
    assert PROBE[kind] in tables

    MIG.downgrade(kind, url, "base")
    assert PROBE[kind] not in _tables(url)


def test_stamp_adopts_existing_schema_without_ddl(tmp_path):
    """The create_all -> Alembic adoption path must not touch data or DDL."""
    from src.persistence import init_db, make_engine

    url = _sqlite(tmp_path, "adopt.db")
    eng = make_engine(url)
    init_db(eng)
    eng.dispose()

    assert MIG.current_revision("core", url) is None
    rev = MIG.stamp_baseline("core", url)
    assert rev == MIG.history("core")[0]["revision"]
    # stamp writes the bookkeeping row only; the business tables stay as they are
    assert "training_runs" in _tables(url)

    # Re-running upgrade after stamp is a no-op instead of a duplicate CREATE
    assert MIG.upgrade("core", url) == rev


def test_upgrade_is_idempotent_and_keeps_rows(tmp_path):
    """A second upgrade must not drop, rewrite or duplicate existing rows."""
    from src.contracts import Proposal, TrustedContext
    from src.persistence import (TrainingRepository, make_engine,
                                 make_session_factory)

    url = _sqlite(tmp_path, "idem.db")
    MIG.upgrade("core", url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    props = {
        "tenant": "TEN-MIG", "class": "C1-MIG", "student": "U-MIG",
        "run": "TR-MIG", "task_version": "TV-MIG",
    }
    ctx = TrustedContext.from_session(props["student"], "student",
                                      props["tenant"], [props["class"]],
                                      "TRC-MIG", "REQ-MIG")
    prop = Proposal(proposal_id="PR-MIG-1", operation_id="OP-MIG-1",
                    proposal_version=1, training_run_id=props["run"],
                    normalized_summary="migration idempotency check",
                    evidence_refs=[], owner_user_id=props["student"],
                    task_version_id=props["task_version"])
    res = TrainingRepository(sf).commit_difficulty(
        ctx=ctx, proposal=prop, trace_id="TRC-MIG")
    assert res.record_id and res.created is True

    MIG.upgrade("core", url)  # second run on a populated database
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM difficulty_records")).scalar() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM audit_records")).scalar() == 1
    eng.dispose()


def test_describe_never_leaks_password():
    """Health output is safe to print in a log or show in the demo page."""
    out = MIG.describe()
    blob = repr(out)
    for secret in ("v2localonly", "supersecret", "password="):
        assert secret not in blob
    for kind in MIG.KINDS:
        assert "url" in out[kind]
        assert "password" not in out[kind]["url"]
