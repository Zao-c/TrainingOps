import sqlite3

import pytest
from sqlalchemy import select

from scripts.generate_semester import DEFAULT_COURSE, DEFAULT_START, DEFAULT_WEEKS, generate
from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.contracts.identity import TrustedContext
from src.persistence.models import AuditRecordRow, EnrollmentRow
from tests.sqlite_integration.test_authz_api import library_db
from tests.sqlite_integration.test_teacher_workbench_api import call, login


@pytest.fixture
def management_app(tmp_path, monkeypatch, library_db):
    monkeypatch.setenv("V2_LIBRARY_DB", library_db)
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    core, biz = tmp_path / "core.db", tmp_path / "core.db-bus.db"
    generate(str(core), str(biz), DEFAULT_START, DEFAULT_WEEKS,
             DEFAULT_COURSE, source_mode="semester")
    app = V2Application(str(core), str(tmp_path / "ckpt.db"), str(tmp_path / "trace.jsonl"),
                        rag_source="none")
    seed_learning_demo(app.Session)
    return app, biz


def test_trend_and_pages_match_filtered_sql(management_app):
    app, path = management_app
    admin = login(app, "admin_a")
    prefix = "/api/teacher/ops/"
    with sqlite3.connect(path) as conn:
        device, start = conn.execute(
            "select resource_id, substr(started_at,1,10) from equipment_usage limit 1").fetchone()
        # Keep an observation in the last fractional second of the date being queried.
        conn.execute("update equipment_usage set started_at=? where resource_id=?",
                     (start + "T23:59:59.999+00:00", device))
        expected_bookings = conn.execute(
            "select booking_id from bookings where booking_date=? and "
            "coalesce(nullif(equipment_id,''),resource_id)=? order by id", (start, device)).fetchall()
        expected_usage = conn.execute(
            "select usage_id from equipment_usage where substr(started_at,1,10)=? and resource_id=?",
            (start, device)).fetchall()
    query = f"?class_id=C1-SYN&date_from={start}&date_to={start}&equipment_id={device}"
    assert call(app, prefix + "trends" + query, admin)[1]["days"] == [
        {"date": start, "bookings": len(expected_bookings), "usage": len(expected_usage)}]
    totals = call(app, prefix + "equipment" + query, admin)[1]["totals"]
    assert totals["bookings"] == len(expected_bookings)
    assert totals["usage"] == len(expected_usage)
    for segment, key, expected in [
        ("bookings", "booking_id", expected_bookings), ("usage", "usage_id", expected_usage),
    ]:
        status, payload = call(app, prefix + "equipment/" + segment + query + "&limit=1", admin)
        assert status == 200 and payload["total"] == len(expected)
        assert [row[key] for row in payload["items"]] == [row[0] for row in expected[:1]]
        status, payload = call(app, prefix + "equipment/" + segment + query
                               + f"&limit=1&offset={len(expected)}", admin)
        assert status == 200 and payload["total"] == len(expected) and payload["items"] == []
    assert call(app, prefix + "trends?date_to=2026-02-31", admin)[0] == 400
    assert call(app, prefix + "equipment/bookings?offset=-1", admin)[0] == 400
    teacher = login(app, "teacher_b")
    assert call(app, prefix + "trends?class_id=C1-SYN", teacher)[0] == 403


def test_audit_and_grants_require_admin_and_keep_tenant_history(management_app):
    app, path = management_app
    admin, teacher, student = (login(app, role) for role in ("admin_a", "teacher_a", "student_a"))
    grants = "/api/admin/grants"
    audit = "/api/admin/audit?record_id="
    with sqlite3.connect(path) as conn:
        usage_id, booking_id = conn.execute(
            "select usage_id, booking_id from equipment_usage").fetchone()
        expected = {row[0] for row in conn.execute(
            "select action from audit_bookings where record_id=?", (booking_id,))}
    assert {"CREATE_BOOKING_PENDING", "APPROVE_BOOKING", "START_TRAINING"} <= expected
    assert {item["action"] for item in call(app, audit + usage_id, admin)[1]["items"]} == expected
    for actor in (teacher, student):
        assert call(app, grants, actor)[0] == 403
        assert call(app, audit + booking_id, actor)[0] == 403

    grant = {"action": "grant", "class_id": "C2-SYN", "course_code": "ROB-OFL", "confirmed": True}
    assert call(app, grants, admin, dict(grant, confirmed=False))[0] == 400
    assert call(app, grants, admin, dict(grant, action=[]))[0] == 400
    assert call(app, grants, admin, dict(grant, class_id="FOREIGN"))[0] == 403
    assert call(app, grants, teacher, grant)[0] == 403
    result = call(app, grants, admin, grant)[1]["outcome"]
    gid = result["grant_id"]
    assert result["reason"] == "created"
    assert call(app, grants, admin, grant)[1]["outcome"]["reason"] == "duplicate"
    assert any(row["grant_id"] == gid for row in call(app, grants, admin)[1]["courses"])
    assert call(app, grants, admin, dict(grant, action="revoke"))[1]["outcome"]["reason"] == "removed"
    assert all(row["grant_id"] != gid for row in call(app, grants, admin)[1]["courses"])
    assert {item["action"] for item in call(app, audit + gid, admin)[1]["items"]} == {
        "management.grant_course", "management.revoke_course"}
    with app.Session() as session:
        events = session.scalars(select(AuditRecordRow).where(AuditRecordRow.record_id == gid)).all()
        assert len(events) == 4
        session.add(EnrollmentRow(user_id="FOREIGN-STUDENT", class_id="C1-SYN",
                                  role="student", tenant_id="FOREIGN"))
        session.commit()
    alien = TrustedContext.from_session("FOREIGN-ADMIN", "admin", "FOREIGN", [], "T", "R")
    for record in (booking_id, usage_id, gid):
        assert app.management.dispatch("GET", "/api/admin/audit", {"record_id": record},
                                       alien, {}) == (200, {"items": []})
    assert call(app, audit + booking_id, admin)[1]["items"] == []
    assert len(call(app, audit + gid, admin)[1]["items"]) == 2
    legacy = "/api/library/authorization/"
    for action in ("grant", "revoke"):
        assert call(app, legacy + action, admin,
                    {"class_id": "C1-SYN", "course_code": "ELEC"})[0] == 403
    assert call(app, legacy + "grant", admin,
                {"class_id": "C2-SYN", "course_code": "ELEC"})[1]["created"]
