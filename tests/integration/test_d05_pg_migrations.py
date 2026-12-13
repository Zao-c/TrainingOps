# -*- coding: utf-8 -*-
"""Agent A / V2-D05 item 2: REAL PostgreSQL Alembic migration-chain evidence.

This module is NOT a SQLite substitute. It creates/drops REAL UTF8 PostgreSQL
scratch databases through scripts/d05_pg_env.py (which reads the DSN from a temp
file outside the repo). Every test is SKIPPED with an explicit NOT PERFORMED
reason when the isolated real-PG instance is unavailable.

Run (from repo root):
  V2_D05_PG=1 .venv/Scripts/python.exe -m pytest \
      tests/integration/test_d05_pg_migrations.py -v -o addopts="" -s
"""
from __future__ import annotations

import os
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
    pytest.mark.skipif(not GATE, reason="NOT PERFORMED: V2_D05_PG!=1 or isolated real PG unavailable"),
]

CORE_HEAD = "c9d1e5f2a3b4"
CORE_PREV = "b8f4c2e61a07"
BIZ_HEAD = "92c3f41da314"

CORE_TABLES = {
    "audit_records", "difficulty_records", "enrollments", "material_refs",
    "published_tasks", "training_runs", "course_grants", "material_grants",
    "material_shares", "task_claims", "training_progress_events",
    "task_review_records", "users", "auth_sessions", "auth_login_attempts",
}
BIZ_TABLES = {
    "anomaly_reports", "anomaly_verifications", "audit_anomalies",
    "audit_bookings", "audit_verifications", "bookings", "equipment",
    "repair_tickets", "verification_records",
}


@pytest.fixture()
def scratch():
    """One disposable, REAL UTF8 PostgreSQL database per test."""
    name = "v2_d05_mig_" + os.environ.get("V2_D05_RUN", "run")
    info = E.create_db(name)
    try:
        yield info
    finally:
        E.drop_db(name)


def _log(label, value):
    print("\n[EVIDENCE] %s = %s" % (label, value), flush=True)


def test_D05_M1_empty_db_upgrade_creates_full_core_and_business_chains(scratch):
    """Empty DB -> MIG.upgrade('core'/'business') -> all tables + 2 version tables."""
    url = scratch["sa_url"]
    _log("scratch_db_encoding", scratch["encoding"])
    assert scratch["encoding"] == "UTF8"

    hist_core = MIG.history("core", url)
    hist_biz = MIG.history("business", url)
    _log("core_history", [(h["revision"], h["down_revision"]) for h in hist_core])
    _log("business_history", [(h["revision"], h["down_revision"]) for h in hist_biz])
    assert [h["revision"] for h in hist_core] == [
        CORE_HEAD, CORE_PREV, "7e21d4a9c5f3", "3c1f7a4d9b20", "d962b85a378c"]
    assert [h["revision"] for h in hist_biz] == [BIZ_HEAD]

    before = set(E.tables(url))
    assert before == set(), before

    core_rev = MIG.upgrade("core", url)
    biz_rev = MIG.upgrade("business", url)
    _log("core_revision_after_upgrade", core_rev)
    _log("business_revision_after_upgrade", biz_rev)
    assert core_rev == CORE_HEAD and biz_rev == BIZ_HEAD

    tables = set(E.tables(url))
    _log("all_tables_after_upgrade", sorted(tables))
    assert CORE_TABLES <= tables, sorted(CORE_TABLES - tables)
    assert BIZ_TABLES <= tables, sorted(BIZ_TABLES - tables)
    assert {"alembic_version_core", "alembic_version_business"} <= tables

    # Independent version tables, independent rows.
    import psycopg
    with psycopg.connect(E.plain(url)) as c:
        vc = c.execute("select version_num from alembic_version_core").fetchone()[0]
        vb = c.execute("select version_num from alembic_version_business").fetchone()[0]
        vc = vc.decode() if isinstance(vc, bytes) else vc
        vb = vb.decode() if isinstance(vb, bytes) else vb
    _log("alembic_version_core", vc)
    _log("alembic_version_business", vb)
    assert (vc, vb) == (CORE_HEAD, BIZ_HEAD)


def test_D05_M2_upgrade_downgrade_reupgrade_roundtrip(scratch):
    """upgrade -> downgrade(-1) -> upgrade, on real PG, both contexts."""
    url = scratch["sa_url"]
    assert MIG.upgrade("core", url) == CORE_HEAD
    assert MIG.upgrade("business", url) == BIZ_HEAD

    c_down = MIG.downgrade("core", url, "-1")
    tables_after_down = set(E.tables(url))
    _log("core_revision_after_downgrade_-1", c_down)
    _log("core_tables_dropped_by_downgrade",
         sorted({"task_review_records", "users", "auth_sessions", "auth_login_attempts"} - tables_after_down))
    assert c_down == CORE_PREV
    # The last core revision added users/auth_sessions/auth_login_attempts and
    # task_review_records is from an earlier revision -> still present.
    assert {"users", "auth_sessions", "auth_login_attempts"}.isdisjoint(tables_after_down)
    assert "task_review_records" in tables_after_down

    assert MIG.upgrade("core", url) == CORE_HEAD
    assert {"users", "auth_sessions", "auth_login_attempts"} <= set(E.tables(url))

    # business has a single revision: downgrade(-1) -> base (no revision row),
    # then upgrade recreates everything.
    b_down = MIG.downgrade("business", url, "-1")
    _log("business_revision_after_downgrade_-1", repr(b_down))
    assert b_down == ""  # version table empty at base
    assert BIZ_TABLES.isdisjoint(set(E.tables(url)))
    assert MIG.upgrade("business", url) == BIZ_HEAD
    assert BIZ_TABLES <= set(E.tables(url))


def test_D05_M3_version_tables_are_independent(scratch):
    """Downgrading ONE context must not move the other context's version."""
    url = scratch["sa_url"]
    MIG.upgrade("core", url)
    MIG.upgrade("business", url)
    import psycopg

    def revs():
        with psycopg.connect(E.plain(url)) as c:
            return (
                c.execute("select version_num from alembic_version_core").fetchone()[0],
                c.execute("select version_num from alembic_version_business").fetchone()[0],
            )

    before = revs()
    MIG.downgrade("core", url, "-1")
    after = revs()
    _log("version_tables_before_core_downgrade", before)
    _log("version_tables_after_core_downgrade", after)
    assert after[0] != before[0] and after[1] == before[1]
    # business head remains while core is one step behind
    MIG.upgrade("business", url)  # no-op
    assert revs()[1] == before[1]


def test_D05_M4_failed_migration_rolls_back_and_keeps_good_revision(scratch, tmp_path):
    """A deliberately broken revision must leave the DB on the last GOOD rev."""
    url = scratch["sa_url"]
    good = MIG.upgrade("core", url)
    # Insert a bad revision on top of head, via a second version_locations dir.
    bad_dir = tmp_path / "versions_bad"
    bad_dir.mkdir()
    (bad_dir / "ffffffffffff_broken.py").write_text(
        "revision = 'ffffffffffff'\n"
        "down_revision = %r\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "def upgrade():\n"
        "    from alembic import op\n"
        "    op.execute('CREATE TABLE d05_should_never_exist (id int)')\n"
        "    raise RuntimeError('simulated DDL failure')\n"
        "def downgrade():\n"
        "    pass\n" % good,
        encoding="utf-8",
    )
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option(
        "version_locations",
        os.pathsep.join([str(ROOT / "migrations" / "versions" / "core"), str(bad_dir)]))
    cfg.attributes["db"] = "core"
    cfg.attributes["url"] = url

    with pytest.raises(Exception) as ei:
        command.upgrade(cfg, "head")
    _log("failed_migration_exception", type(ei.value).__name__ + ": " + str(ei.value)[:160])

    assert MIG.current_revision("core", url) == good
    tables_after = set(E.tables(url))
    _log("revision_after_failed_migration", MIG.current_revision("core", url))
    _log("d05_should_never_exist_present", "d05_should_never_exist" in tables_after)
    assert "d05_should_never_exist" not in tables_after, "partial DDL must roll back"
    assert CORE_TABLES <= tables_after
