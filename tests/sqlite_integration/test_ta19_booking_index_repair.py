"""Lock in booking hold recovery across the supported migration versions."""
from contextlib import closing
import sqlite3

import pytest

from tests.sqlite_integration.test_ta18_sqlite_downgrade import HEAD, OLD, HOLDING, T, migrate, seed_compatible


LEGACY = "a4c1b2d3e5f6"
BASELINE = "92c3f41da314"


def _migrate_ok(db, action, revision=""):
    outcome = migrate(str(db), action, revision)
    assert outcome.returncode == 0, outcome.stderr
    return outcome.stdout


def _snapshot(db):
    with closing(sqlite3.connect(db)) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version_business").fetchone()
        indexes = dict(conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' "
            "AND tbl_name='bookings' AND name LIKE 'uq_booking_hold%'"
        ))
        bookings = conn.execute("SELECT * FROM bookings ORDER BY id").fetchall()
        audits = conn.execute("SELECT * FROM audit_bookings ORDER BY id").fetchall()
    return version, indexes, bookings, audits


@pytest.fixture
def business_db(tmp_path):
    db = tmp_path / "business.db"
    _migrate_ok(db, "upgrade")
    return db


def _install_expression_index(conn):
    conn.execute("DROP INDEX uq_booking_hold")
    conn.execute(
        "CREATE UNIQUE INDEX uq_booking_hold ON bookings "
        "((CASE WHEN equipment_id = '' THEN resource_id ELSE equipment_id END), time_slot) "
        f"WHERE status IN ({HOLDING})"
    )


@pytest.mark.parametrize("revision", [LEGACY, OLD])
def test_repair_respects_healthy_old_index_and_restores_it_if_missing(business_db, revision):
    seed_compatible(str(business_db))
    _migrate_ok(business_db, "downgrade", revision)
    healthy = _snapshot(business_db)
    assert healthy[0] == (revision,)
    assert "CASE" not in healthy[1]["uq_booking_hold"].upper()
    assert "already present" in _migrate_ok(business_db, "repair")
    assert _snapshot(business_db) == healthy

    with closing(sqlite3.connect(business_db)) as conn:
        conn.execute("DROP INDEX uq_booking_hold")
        conn.commit()
    assert "recreated" in _migrate_ok(business_db, "repair")
    assert _snapshot(business_db) == healthy
    assert "already present" in _migrate_ok(business_db, "repair")

    with closing(sqlite3.connect(business_db)) as conn, pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(
            "INSERT INTO bookings (booking_id, class_id, student_user_id, equipment_id, "
            "time_slot, purpose, status, operation_id, approver_user_id, created_at) "
            "SELECT 'BK-DUP', class_id, student_user_id, equipment_id, time_slot, "
            "purpose, status, 'OP-DUP', approver_user_id, created_at "
            "FROM bookings WHERE booking_id='BK-C1'"
        )


def test_repair_undoes_the_previous_wrong_shape_on_d7(business_db):
    seed_compatible(str(business_db))
    _migrate_ok(business_db, "downgrade", OLD)
    healthy = _snapshot(business_db)
    with closing(sqlite3.connect(business_db)) as conn:
        _install_expression_index(conn)
        conn.commit()

    assert "recreated" in _migrate_ok(business_db, "repair")
    assert _snapshot(business_db) == healthy


@pytest.mark.parametrize("revision", [None, "unknown_revision", BASELINE])
def test_repair_refuses_unsupported_revisions_without_ddl(business_db, revision):
    if revision == BASELINE:
        _migrate_ok(business_db, "downgrade", BASELINE)
    else:
        with closing(sqlite3.connect(business_db)) as conn:
            conn.execute("DROP INDEX uq_booking_hold")
            conn.execute("DELETE FROM alembic_version_business")
            if revision:
                conn.execute("INSERT INTO alembic_version_business VALUES (?)", (revision,))
            conn.commit()
    before = _snapshot(business_db)

    result = migrate(str(business_db), "repair")

    assert result.returncode == 1
    assert f"does not support revision {revision or 'unversioned'}" in result.stderr
    assert _snapshot(business_db) == before


def test_repair_refuses_a_mismatched_schema_without_dropping_its_index(business_db):
    seed_compatible(str(business_db))
    _migrate_ok(business_db, "downgrade", LEGACY)
    with closing(sqlite3.connect(business_db)) as conn:
        conn.execute("UPDATE alembic_version_business SET version_num=?", (HEAD,))
        conn.commit()
    before = _snapshot(business_db)
    result = migrate(str(business_db), "repair")

    assert result.returncode == 1
    assert "missing booking_date, resource_id" in result.stderr
    assert _snapshot(business_db) == before


def test_failed_rebuild_rolls_back_the_index_drop_and_preserves_bookings(business_db):
    _migrate_ok(business_db, "downgrade", OLD)
    with closing(sqlite3.connect(business_db)) as conn:
        _install_expression_index(conn)
        conn.executemany(
            "INSERT INTO bookings (booking_id, class_id, student_user_id, equipment_id, "
            "time_slot, purpose, status, operation_id, approver_user_id, created_at, resource_id) "
            "VALUES (?, ?, 'student', '', '2026-11-09T13:00', 'synthetic', 'pending', ?, '', 'now', ?)",
            [(f"BK-{node}", T["class_1"], f"OP-{node}", node) for node in ("WS-A", "WS-B")],
        )
        conn.commit()
    before = _snapshot(business_db)

    result = migrate(str(business_db), "repair")

    assert result.returncode == 1
    assert "UNIQUE constraint failed" in result.stderr
    assert _snapshot(business_db) == before
