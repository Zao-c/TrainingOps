"""REAL PostgreSQL material-authorization tests (RAG-REAL-AUTHZ-02).

These are NOT local substitutes. Every test here runs against a REAL PostgreSQL
database and is SKIPPED - with an explicit "NOT PERFORMED" reason - unless a
disposable server is configured. A green SQLite run (tests/unit/
test_authz_model.py) is NOT PostgreSQL evidence and must never be reported as
such: SQLite does not enforce the same constraints, does not have the same
transaction/concurrency behaviour and does not reproduce server-side type
coercion.

Required environment (URLs are never committed):
    V2_PG_AUTHZ_DSN=postgresql://user:pw@127.0.0.1:5433/postgres
        maintenance DSN: scratch databases are created/dropped from it
    V2_PG_AUTHZ_TEMPLATE=v2_pg_authz_<run>      (scratch DB name, optional)

Run:
    .venv/Scripts/python.exe -m pytest tests/integration/test_authz_pg.py \
        -q -o addopts=""

Without those variables the run must print "N skipped" and the reason text must
contain NOT PERFORMED - that is the honest state of the PG evidence.
"""
import os

import pytest

from src.persistence import migrate as MIG

ADMIN_DSN = os.environ.get("V2_PG_AUTHZ_DSN", "")
TEMPLATE = os.environ.get("V2_PG_AUTHZ_TEMPLATE", "v2_pg_authz_r12")

skip_reason = ("real PostgreSQL material-authorization gated: V2_PG_AUTHZ_DSN "
               "not set -> NOT PERFORMED (SQLite unit results are NOT real-PG "
               "evidence; no DSN was available in this environment)")

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not ADMIN_DSN, reason=skip_reason)]

AUTHZ_TABLES = {"course_grants", "material_grants", "material_shares"}


# ---------------------------------------------------------------------------
# helpers: real psycopg against a scratch database
# ---------------------------------------------------------------------------
def _plain(url):
    """Strip SQLAlchemy's driver suffix: libpq/psycopg rejects '+psycopg'."""
    return (url.replace("postgresql+psycopg://", "postgresql://")
               .replace("postgres://", "postgresql://"))


def _psycopg():
    return pytest.importorskip("psycopg")


def _admin_exec(sql, params=None):
    psycopg = _psycopg()
    with psycopg.connect(_plain(ADMIN_DSN), autocommit=True) as c:
        cur = c.execute(sql, params or ())
        return cur.fetchall() if cur.description else []


def _fresh_db(name):
    _admin_exec('DROP DATABASE IF EXISTS "' + name + '" WITH (FORCE)')
    _admin_exec('CREATE DATABASE "' + name + '"')
    return _plain(ADMIN_DSN).rsplit("/", 1)[0] + "/" + name


def _sa_url(plain_url):
    return plain_url.replace("postgresql://", "postgresql+psycopg://", 1)


@pytest.fixture()
def scratch():
    """A disposable real PostgreSQL database, dropped afterwards."""
    url = _fresh_db(TEMPLATE)
    try:
        yield {"name": TEMPLATE, "url": url, "sa_url": _sa_url(url)}
    finally:
        _admin_exec('DROP DATABASE IF EXISTS "' + TEMPLATE + '" WITH (FORCE)')


def _tables(plain_url):
    psycopg = _psycopg()
    with psycopg.connect(plain_url) as c:
        rows = c.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' ORDER BY 1").fetchall()
    return {r[0] for r in rows}


# ---------------------------------------------------------------------------
# 1. DDL: the real migration creates/drops the tables on PostgreSQL
# ---------------------------------------------------------------------------
def test_migration_creates_the_three_tables_on_real_postgres(scratch):
    rev = MIG.upgrade("core", scratch["sa_url"], "3c1f7a4d9b20")
    assert rev == "3c1f7a4d9b20"

    tables = _tables(scratch["url"])
    assert AUTHZ_TABLES <= tables
    # The baseline tables must still be there - the revision only adds.
    assert {"training_runs", "audit_records", "difficulty_records"} <= tables


def test_downgrade_removes_only_the_authorization_tables(scratch):
    MIG.upgrade("core", scratch["sa_url"], "3c1f7a4d9b20")
    assert MIG.downgrade("core", scratch["sa_url"], "-1") == "d962b85a378c"

    tables = _tables(scratch["url"])
    assert not (AUTHZ_TABLES & tables)
    assert {"training_runs", "audit_records"} <= tables

    # And it must be re-appliable (rollback then redeploy).
    assert MIG.upgrade("core", scratch["sa_url"], "3c1f7a4d9b20") == "3c1f7a4d9b20"


def test_unique_constraints_exist_in_the_real_catalog(scratch):
    """Name the constraints the code relies on; PostgreSQL is the authority."""
    MIG.upgrade("core", scratch["sa_url"])
    psycopg = _psycopg()
    with psycopg.connect(scratch["url"]) as c:
        rows = c.execute(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = %s::regclass", ("course_grants",)).fetchall()
    names = {r[0] for r in rows}
    assert "uq_course_grant" in names


# ---------------------------------------------------------------------------
# 2. real writes: idempotency enforced by the server, not by Python alone
# ---------------------------------------------------------------------------
def _session(scratch):
    from src.persistence import init_db, make_engine, make_session_factory
    eng = make_engine(scratch["sa_url"])
    init_db(eng, None)
    return eng, make_session_factory(eng)


def test_grants_and_scope_round_trip_on_real_postgres(scratch):
    from src.authz import grant_course, grant_material, resolve_material_scope, share_material
    from src.contracts import TrustedContext

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-PG-C1")
            grant_material(s, "C2-SYN", "doc_4c9041c572140bdc", "ROB-OP",
                           granted_by="U-SYN-T1", operation_id="OP-PG-DOC")
            share_material(s, "doc_df530d4ea4f229c3", granted_by="U-SYN-T1",
                           operation_id="OP-PG-SHARE")
            s.commit()

        with sf() as s:
            c1 = resolve_material_scope(
                s, TrustedContext.from_session("U-SYN-A", "student", "TEN-SYN",
                                               ["C1-SYN"], "TRC-PG", "REQ-PG"))
            c2 = resolve_material_scope(
                s, TrustedContext.from_session("U-SYN-B", "student", "TEN-SYN",
                                               ["C2-SYN"], "TRC-PG", "REQ-PG"))
            assert c1.course_codes == ("ELEC",)
            assert c1.doc_ids == ()
            assert c2.course_codes == ()                     # least privilege held
            assert c2.doc_ids == ("doc_4c9041c572140bdc",)
            assert "doc_df530d4ea4f229c3" in c1.shared_doc_ids
            assert "doc_df530d4ea4f229c3" in c2.shared_doc_ids
    finally:
        eng.dispose()


def test_duplicate_grant_is_rejected_by_the_server_unique_key(scratch):
    """The idempotency of the grant API must be backed by the real constraint."""
    from src.authz import grant_course
    from src.persistence import CourseGrantRow

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            first = grant_course(s, "PG-UNIQUE-CLASS", "ELEC", granted_by="U-SYN-T1",
                                 operation_id="OP-PG-U1")
            s.commit()
            second = grant_course(s, "PG-UNIQUE-CLASS", "ELEC", granted_by="U-SYN-T1",
                                  operation_id="OP-PG-U2")
            s.commit()
            assert first.created is True and second.created is False
            assert second.reason == "duplicate"

            # Bypassing the API must be refused by PostgreSQL itself.
            from sqlalchemy import select
            from sqlalchemy.exc import IntegrityError
            rows = s.execute(select(CourseGrantRow).where(
                CourseGrantRow.class_id == "PG-UNIQUE-CLASS")).scalars().all()
            assert len(rows) == 1
            s.add(CourseGrantRow(class_id="PG-UNIQUE-CLASS", course_code="ELEC",
                                 grant_id="GRC-MANUAL", operation_id="OP-PG-U3",
                                 granted_by="U-SYN-T1",
                                 granted_at="2026-11-09 00:00:00+0000",
                                 note="", created_at="2026-11-09 00:00:00+0000"))
            with pytest.raises(IntegrityError):
                s.commit()
            s.rollback()
    finally:
        eng.dispose()


def test_failed_grant_transaction_leaves_no_audit_row_on_postgres(scratch):
    """Grant + audit are one transaction: a rollback must remove both."""
    from src.authz import grant_course
    from sqlalchemy import func, select
    from src.persistence import AuditRecordRow, CourseGrantRow

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-PG-RB")
            s.rollback()
        with sf() as s:
            assert s.execute(select(func.count()).select_from(CourseGrantRow)).scalar_one() == 0
            assert s.execute(select(func.count()).select_from(AuditRecordRow)).scalar_one() == 0
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 3. un-migrated real database: fail closed, no 500
# ---------------------------------------------------------------------------
def test_resolver_denies_on_a_real_unmigrated_database(scratch):
    """Baseline-only PostgreSQL (no authz tables) must deny, not raise."""
    from src.authz import material_scope_provisioned, resolve_material_scope
    from src.contracts import TrustedContext

    MIG.upgrade("core", scratch["sa_url"], "d962b85a378c")
    assert not (AUTHZ_TABLES & _tables(scratch["url"]))

    from src.persistence import make_engine, make_session_factory
    eng = make_engine(scratch["sa_url"])
    sf = make_session_factory(eng)
    try:
        with sf() as s:
            scope = resolve_material_scope(
                s, TrustedContext.from_session("U-SYN-A", "student", "TEN-SYN",
                                               ["C1-SYN"], "TRC-PG", "REQ-PG"))
            assert scope.empty is True
            assert scope.course_codes == ()
            assert material_scope_provisioned(s) is False
    finally:
        eng.dispose()

# ---------------------------------------------------------------------------
# 4. RAG-AUTHZ-HARDEN-03: revoke + audit on REAL PostgreSQL
#
# These cases exist so that the round-13 surface (revoke_course /
# revoke_material, the Admin service, and the revoke audit row) is proven
# against a real server - not just SQLite - the moment a DSN is available.
# Without V2_PG_AUTHZ_DSN the whole module is skipped with the module-level
# "NOT PERFORMED" reason above: SQLite results are NOT PostgreSQL evidence.
# ---------------------------------------------------------------------------
def test_revoke_removes_the_row_and_writes_one_revoke_audit_on_postgres(scratch):
    """Revoke is a real DELETE + an audit row, in one server transaction."""
    from sqlalchemy import func, select
    from src.authz import grant_course, revoke_course
    from src.persistence import AuditRecordRow, CourseGrantRow

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            g = grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                             operation_id="OP-PG-RV-G")
            s.commit()
            r = revoke_course(s, "C1-SYN", "ELEC", revoked_by="U-SYN-T1",
                              operation_id="OP-PG-RV-R")
            s.commit()
            assert r.removed is True and r.grant_id == g.grant_id

        with sf() as s:
            assert s.execute(select(func.count()).select_from(
                CourseGrantRow)).scalar_one() == 0
            revoked = s.execute(select(AuditRecordRow).where(
                AuditRecordRow.action == "authz.revoke_course")).scalars().all()
            assert len(revoked) == 1
            assert revoked[0].record_id == g.grant_id
    finally:
        eng.dispose()


def test_repeat_revoke_is_idempotent_on_real_postgres(scratch):
    """Server-side idempotency: a second revoke changes nothing and audits once."""
    from sqlalchemy import func, select
    from src.authz import grant_course, revoke_course
    from src.persistence import AuditRecordRow, CourseGrantRow

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-PG-IDEM-G")
            s.commit()
            first = revoke_course(s, "C1-SYN", "ELEC", revoked_by="U-SYN-T1",
                                  operation_id="OP-PG-IDEM-R1")
            s.commit()
            second = revoke_course(s, "C1-SYN", "ELEC", revoked_by="U-SYN-T1",
                                   operation_id="OP-PG-IDEM-R2")
            s.commit()
            assert first.removed is True
            assert second.removed is False and second.reason == "not_found"

        with sf() as s:
            assert s.execute(select(func.count()).select_from(
                CourseGrantRow)).scalar_one() == 0
            assert s.execute(select(func.count()).select_from(
                AuditRecordRow).where(AuditRecordRow.action ==
                                      "authz.revoke_course")).scalar_one() == 1
    finally:
        eng.dispose()


def test_revoke_operation_id_replay_uses_the_audit_row_on_real_postgres(scratch):
    """operation_id replay must be recognised after the grant row is gone."""
    from sqlalchemy import func, select
    from src.authz import grant_course, revoke_course
    from src.persistence import AuditRecordRow, CourseGrantRow

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-PG-RPL-G")
            s.commit()
            first = revoke_course(s, "C1-SYN", "ELEC", revoked_by="U-SYN-T1",
                                  operation_id="OP-PG-RPL-R")
            s.commit()
            # Re-grant the same natural key, then replay the SAME revoke op.
            grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-PG-RPL-G2")
            s.commit()
            replay = revoke_course(s, "C1-SYN", "ELEC", revoked_by="U-SYN-T1",
                                   operation_id="OP-PG-RPL-R")
            s.commit()
            assert first.removed is True
            assert replay.removed is False and replay.reason == "operation_replay"
            assert replay.grant_id == first.grant_id

        with sf() as s:
            assert s.execute(select(func.count()).select_from(
                CourseGrantRow)).scalar_one() == 1   # replay removed nothing
            assert s.execute(select(func.count()).select_from(
                AuditRecordRow).where(AuditRecordRow.action ==
                                      "authz.revoke_course")).scalar_one() == 1
    finally:
        eng.dispose()


def test_material_revoke_never_cascades_to_the_course_on_real_postgres(scratch):
    """Least privilege on the real server: doc revoke != course revoke."""
    from sqlalchemy import func, select
    from src.authz import grant_course, grant_material, revoke_material
    from src.persistence import CourseGrantRow, MaterialGrantRow

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            grant_course(s, "C1-SYN", "ROB-OP", granted_by="U-SYN-T1",
                         operation_id="OP-PG-CASC-G")
            grant_material(s, "C1-SYN", "doc_4c9041c572140bdc", "ROB-OP",
                           granted_by="U-SYN-T1", operation_id="OP-PG-CASC-M")
            s.commit()
            r = revoke_material(s, "C1-SYN", "doc_4c9041c572140bdc",
                                revoked_by="U-SYN-T1",
                                operation_id="OP-PG-CASC-R")
            s.commit()
            assert r.removed is True

        with sf() as s:
            assert s.execute(select(func.count()).select_from(
                MaterialGrantRow)).scalar_one() == 0
            assert s.execute(select(func.count()).select_from(
                CourseGrantRow)).scalar_one() == 1   # course grant survives
    finally:
        eng.dispose()


def test_admin_service_grants_and_revokes_on_real_postgres(scratch):
    """The Admin service end-to-end against a real server."""
    from src.authz.admin import grant_course_admin, revoke_course_admin
    from src.contracts import TrustedContext
    from src.persistence import CourseGrantRow
    from sqlalchemy import func, select

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    actor = TrustedContext.from_session("U-SYN-ADMIN", "admin", "TEN-SYN",
                                        ["PG-ADMIN-CLASS"], "TRC-PG", "REQ-PG")
    try:
        with sf() as s:
            g = grant_course_admin(s, actor, "PG-ADMIN-CLASS", "ELEC",
                                   operation_id="OP-PG-ADM-G")
            s.commit()
            assert g.ok is True and g.reason == "created"
            dup = grant_course_admin(s, actor, "PG-ADMIN-CLASS", "ELEC",
                                     operation_id="OP-PG-ADM-G2")
            s.commit()
            assert dup.ok is True and dup.reason == "duplicate"
            r = revoke_course_admin(s, actor, "PG-ADMIN-CLASS", "ELEC",
                                    operation_id="OP-PG-ADM-R")
            s.commit()
            assert r.ok is True and r.reason == "removed"

        with sf() as s:
            assert s.execute(select(func.count()).select_from(
                CourseGrantRow).where(CourseGrantRow.class_id == "PG-ADMIN-CLASS")).scalar_one() == 0
    finally:
        eng.dispose()


def test_admin_refuses_teacher_cross_class_on_real_postgres(scratch):
    """Role matrix must be enforced before any write, on the real server too."""
    from src.authz.admin import grant_course_admin
    from src.contracts import TrustedContext
    from src.persistence import CourseGrantRow
    from sqlalchemy import func, select

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    teacher = TrustedContext.from_session("U-SYN-T1", "teacher", "TEN-SYN",
                                          ["C1-SYN"], "TRC-PG", "REQ-PG")
    try:
        with sf() as s:
            out = grant_course_admin(s, teacher, "C2-SYN", "ROB-OP",
                                     operation_id="OP-PG-XCLASS")
            s.commit()
            assert out.ok is False and out.reason == "CLASS_OUT_OF_SCOPE"
            assert s.execute(select(func.count()).select_from(
                CourseGrantRow)).scalar_one() == 0
    finally:
        eng.dispose()


def test_revoke_audit_never_stores_plaintext_actor_on_real_postgres(scratch):
    """actor_hash only: the operator trail must not leak user ids."""
    from sqlalchemy import select
    from src.authz import grant_course, revoke_course
    from src.persistence import AuditRecordRow

    MIG.upgrade("core", scratch["sa_url"])
    eng, sf = _session(scratch)
    try:
        with sf() as s:
            grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-PG-HASH-G")
            revoke_course(s, "C1-SYN", "ELEC", revoked_by="U-SYN-T1",
                          operation_id="OP-PG-HASH-R")
            s.commit()
        with sf() as s:
            rows = s.execute(select(AuditRecordRow)).scalars().all()
            assert rows
            for row in rows:
                assert row.actor_hash and row.actor_hash != "U-SYN-T1"
                assert "U-SYN-T1" not in row.actor_hash
    finally:
        eng.dispose()


def test_authz_tables_are_all_dropped_and_recreated_by_round_trip_on_postgres(scratch):
    """upgrade -> downgrade -> upgrade on PostgreSQL leaves exactly three tables."""
    AUTHZ = {"course_grants", "material_grants", "material_shares"}
    assert MIG.upgrade("core", scratch["sa_url"], "3c1f7a4d9b20") == "3c1f7a4d9b20"
    assert AUTHZ <= _tables(scratch["url"])
    assert MIG.downgrade("core", scratch["sa_url"], "-1") == "d962b85a378c"
    assert not (AUTHZ & _tables(scratch["url"]))
    assert MIG.upgrade("core", scratch["sa_url"], "3c1f7a4d9b20") == "3c1f7a4d9b20"
    assert AUTHZ <= _tables(scratch["url"])


def test_management_trends_and_grant_audit_across_postgres_databases(scratch):
    from src.api.management_routes import ManagementHandlers
    from src.business.models import BookingRow, EquipmentUsageRow
    from src.contracts import TrustedContext
    from src.persistence import make_engine, make_session_factory
    from src.persistence.models import EnrollmentRow
    from src.tasks.ops_dashboard import OpsDashboardService

    biz_name = TEMPLATE + "_biz"
    biz_url = _sa_url(_fresh_db(biz_name))
    core = make_engine(scratch["sa_url"])
    biz = make_engine(biz_url)
    try:
        MIG.upgrade("core", scratch["sa_url"])
        MIG.upgrade("business", biz_url)
        core_sf, biz_sf = make_session_factory(core), make_session_factory(biz)
        ctx = TrustedContext.from_session("MG-ADMIN", "admin", "MG-TENANT", [], "T", "R")
        with core_sf.begin() as session:
            session.add(EnrollmentRow(user_id="MG-STUDENT", class_id="PG-MANAGEMENT-CLASS",
                                      role="student", tenant_id=ctx.tenant_id))
        day = "2026-09-07"
        with biz_sf.begin() as session:
            session.add(BookingRow(booking_id="BK-PG", class_id="PG-MANAGEMENT-CLASS",
                                   student_user_id="MG-STUDENT", equipment_id="",
                                   resource_id="EQ-PG", time_slot="08:00-10:00",
                                   operation_id="OP-BK-PG", booking_date=day, created_at=day))
            session.add(EquipmentUsageRow(usage_id="USE-PG", booking_id="BK-PG",
                                          resource_id="EQ-PG", class_id="PG-MANAGEMENT-CLASS",
                                          operation_id="OP-USE-PG", started_at=day + "T23:59:59.999"))
        ops = OpsDashboardService(core_sf, biz_sf)
        filters = {"class_id": "PG-MANAGEMENT-CLASS", "date_from": day, "date_to": day, "equipment_id": "EQ-PG"}
        assert ops.equipment_trends(ctx, **filters)["days"] == [
            {"date": day, "bookings": 1, "usage": 1}]
        assert ops.booking_detail(ctx, **filters)["total"] == ops.usage_detail(ctx, **filters)["total"] == 1
        routes = ManagementHandlers(ops)
        target = {"class_id": "PG-MANAGEMENT-CLASS", "course_code": "ELEC", "confirmed": True}
        _, granted = routes.dispatch("POST", "/api/admin/grants", {}, ctx, dict(target, action="grant"))
        record_id = granted["outcome"]["grant_id"]
        routes.dispatch("POST", "/api/admin/grants", {}, ctx, dict(target, action="revoke"))
        _, trail = routes.dispatch("GET", "/api/admin/audit", {"record_id": record_id}, ctx, {})
        assert {item["action"] for item in trail["items"]} == {
            "management.grant_course", "management.revoke_course"}
    finally:
        core.dispose()
        biz.dispose()
        _admin_exec('DROP DATABASE IF EXISTS "' + biz_name + '" WITH (FORCE)')
