"""REAL PostgreSQL migration tests (Round 10 / A2).

These are NOT local substitutes: they create and drop real PostgreSQL
databases. Every test is SKIPPED unless V2_PG_MIG_DSN points at a disposable
server, so a SQLite run can never be presented as PostgreSQL evidence.

Environment:
    V2_PG_MIG_DSN=postgresql://user:pw@127.0.0.1:5433/postgres   (maintenance DB)
    V2_PG_MIG_TEMPLATE=v2_pg_mig_<run>                           (scratch DB name)

Run: .venv/Scripts/python.exe -m pytest tests/integration/test_migrations_pg.py \
         -q -o addopts=""
"""
import os

import pytest

from src.persistence import migrate as MIG

ADMIN_DSN = os.environ.get("V2_PG_MIG_DSN", "")
TEMPLATE = os.environ.get("V2_PG_MIG_TEMPLATE", "v2_pg_mig_r10")

skip_reason = ("real PostgreSQL migration gated: V2_PG_MIG_DSN not set "
               "-> NOT PERFORMED (SQLite migration tests are NOT PostgreSQL evidence)")

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not ADMIN_DSN, reason=skip_reason)]


def _plain(url):
    """Strip SQLAlchemy's driver suffix: psycopg (libpq) rejects "+psycopg".

    V2_PG_MIG_DSN may carry either the SQLAlchemy form used by the engine or the
    plain libpq form used by psycopg; normalising here keeps both working.
    """
    return (url.replace("postgresql+psycopg://", "postgresql://")
               .replace("postgres://", "postgresql://"))


def _psycopg():
    psycopg = pytest.importorskip("psycopg")
    return psycopg


def _admin_exec(sql, params=None):
    """Run one statement on the maintenance DB.

    DDL (DROP/CREATE DATABASE) produces no rows, so fetchall() is only used for
    real queries - calling it on a DROP DATABASE raises
    "the last operation did not produce records".
    """
    psycopg = _psycopg()
    with psycopg.connect(_plain(ADMIN_DSN), autocommit=True) as c:
        cur = c.execute(sql, params or ())
        return cur.fetchall() if cur.description else []


def _fresh_db(name):
    """Drop and recreate one scratch database; returns its SQLAlchemy URL."""
    _admin_exec('DROP DATABASE IF EXISTS "' + name + '" WITH (FORCE)')
    _admin_exec('CREATE DATABASE "' + name + '"')
    # Reuse the credentials from the maintenance DSN, swap the database name.
    return _plain(ADMIN_DSN).rsplit("/", 1)[0] + "/" + name


@pytest.fixture()
def scratch():
    name = TEMPLATE
    url = _fresh_db(name)
    yield {"name": name, "url": url,
           "sa_url": url.replace("postgresql://", "postgresql+psycopg://", 1)}
    _admin_exec('DROP DATABASE IF EXISTS "' + name + '" WITH (FORCE)')


def _tables(dsn):
    """Public tables of ONE target database (not the maintenance DB)."""
    psycopg = _psycopg()
    with psycopg.connect(_plain(dsn)) as c:
        rows = c.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' ORDER BY 1").fetchall()
    return {r[0] for r in rows}


def test_upgrade_creates_real_tables_in_both_contexts(scratch):
    core_rev = MIG.upgrade("core", scratch["sa_url"])
    biz_url = scratch["sa_url"].rsplit("/", 1)[0] + "/" + scratch["name"]
    biz_rev = MIG.upgrade("business", biz_url)

    assert core_rev and biz_rev and core_rev != biz_rev
    tables = _tables(scratch["url"])
    assert "alembic_version_core" in tables
    assert "alembic_version_business" in tables
    assert {"training_runs", "difficulty_records", "audit_records"} <= tables
    assert {"anomaly_reports", "verification_records", "equipment"} <= tables
    assert MIG.current_revision("core", scratch["sa_url"]) == core_rev


def test_stamp_keeps_existing_rows(scratch):
    """Adopting a create_all database must preserve data, not recreate it."""
    from src.persistence import init_db, make_engine, make_session_factory
    from src.persistence.seed import seed_synthetic_p01

    url = scratch["sa_url"]
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)  # the pre-migration path
    sf = make_session_factory(eng)
    eng.dispose()

    assert MIG.current_revision("core", url) is None
    rev = MIG.stamp_baseline("core", url)
    assert rev

    from sqlalchemy import text
    eng = make_engine(url)
    with eng.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM training_runs")).scalar()
    eng.dispose()
    assert n >= 1, "stamp must not wipe seeded rows"
    assert MIG.upgrade("core", url) == rev  # no-op, no duplicate CREATE


def test_failed_migration_rolls_back_and_keeps_revision(scratch, tmp_path):
    """A broken revision must leave the database on the previous revision."""
    url = scratch["sa_url"]
    good = MIG.upgrade("core", url)

    # Write a deliberately broken revision on top of head into a temp dir and
    # point Alembic at it through a second version location.
    bad_dir = tmp_path / "versions_bad"
    bad_dir.mkdir()
    (bad_dir / "ffffffffffff_broken.py").write_text(
        "revision = 'ffffffffffff'\n"
        "down_revision = %r\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "def upgrade():\n"
        "    raise RuntimeError('simulated DDL failure')\n"
    )
    script = (bad_dir / "ffffffffffff_broken.py")
    text = script.read_text().replace("%r", repr(good))
    script.write_text(text)

    from alembic import command
    from alembic.config import Config

    cfg = Config(os.path.join(MIG.ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(MIG.ROOT, "migrations"))
    cfg.set_main_option("version_locations",
                        ",".join([os.path.join(MIG.ROOT, "migrations", "versions", "core"),
                                  str(bad_dir)]))
    cfg.attributes["db"] = "core"
    cfg.attributes["url"] = url

    with pytest.raises(Exception):
        command.upgrade(cfg, "head")

    # The database must still report the last GOOD revision, not the broken one.
    assert MIG.current_revision("core", url) == good
