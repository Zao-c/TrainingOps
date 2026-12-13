import json
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD
from src.business.models import AnomalyReportRow, BookingRow, EquipmentUsageRow
from src.persistence.models import EnrollmentRow


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    app = V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(app.Session)
    return app


def call(app, path, token="", data=None):
    status, _, payload = app.dispatch("GET" if data is None else "POST", path,
                                      {"X-Session-Token": token}, json.dumps(data).encode() if data is not None else b"")
    return status, json.loads(payload)


def login(app, username):
    status, data = call(app, "/api/auth/login", data={"username": username, "password": SEED_PASSWORD})
    assert status == 200
    return data["token"]


def active_task(app, token):
    _, result = call(app, "/api/student/tasks", token)
    return next(task for task in result["tasks"] if task["claim_status"] == "claimed")


def book(app, token, task, **updates):
    payload = dict(operation_id=uuid4().hex, resource_id="EQ-SYN-BUS-001", date="2030-04-02",
                   start="09:00", end="10:00", purpose="步骤实训", task_version_id=task["task_version_id"])
    return call(app, "/api/student/bookings", token, dict(payload, **updates))


def test_booking_ownership_availability_and_use(app):
    a, c, teacher, outsider = [login(app, user) for user in ("student_a", "student_c", "teacher_a", "teacher_b")]
    task = active_task(app, a)
    scopes = "/api/student/bookings"
    op = uuid4().hex
    status, pending = book(app, a, task, operation_id=op)
    assert status == 200, pending
    identifier = pending["result"]["record_id"]
    assert pending["result"]["status"] == "pending"
    assert book(app, a, task, operation_id=op)[1]["result"]["record_id"] == identifier
    assert not book(app, a, task, operation_id=op)[1]["result"]["created"]
    assert call(app, scopes, c)[1]["bookings"] == []
    assert call(app, "/api/booking/detail?booking_id=" + identifier, c)[0] == 403
    assert call(app, scopes + "/" + identifier + "/cancel", c, {})[0] == 403
    assert call(app, "/api/teacher/practice/approve", outsider,
                {"booking_id": identifier, "decision": "approved"})[0] == 403
    assert call(app, "/api/teacher/practice/approve", teacher,
                {"booking_id": identifier, "decision": "approved"})[1]["result"]["status"] == "approved"
    probe = scopes + "/availability?resource_id=EQ-SYN-BUS-001&date=2030-04-02"
    assert call(app, probe + "&start=09:30&end=10:30", a)[1]["reason"] == "resource_conflict"
    assert call(app, probe + "&start=10:00&end=11:00", a)[1]["available"]
    status, result = book(app, a, task, start="09:30", end="10:30")
    assert status == 400 and result["detail"] == {"reason_code": "resource_conflict"}
    _, adjacent = book(app, a, task, start="10:00", end="11:00")
    adjacent_id = adjacent["result"]["record_id"]
    assert call(app, scopes + "/" + adjacent_id + "/cancel", a, {})[1]["result"]["status"] == "cancelled"
    for action, state in (("start", "in_use"), ("finish", "completed"), ("release", "released")):
        assert call(app, scopes + "/" + identifier + "/" + action, a, {})[1]["result"]["status"] == state
    with app.extended.Session() as session:
        booking = session.scalar(select(BookingRow).where(BookingRow.booking_id == identifier))
        usage = session.scalar(select(EquipmentUsageRow).where(EquipmentUsageRow.booking_id == identifier))
        assert booking.task_version_id == task["task_version_id"]
        assert usage.training_run_id == booking.training_run_id
        assert usage.status == "released"


def test_reports_preview_is_read_only_and_verification_is_separate(app):
    a, c, teacher = [login(app, user) for user in ("student_a", "student_c", "teacher_a")]
    task = active_task(app, a)
    path = "/api/student/reports"
    status, draft = call(app, path + "/preview", a, {
        "category": "EQUIPMENT", "severity": 2, "description": "仿真实训工位提示异常",
        "task_version_id": task["task_version_id"],
    })
    assert status == 200 and draft["writes"] == 0, draft
    with app.extended.Session() as session:
        assert session.scalar(select(func.count()).select_from(AnomalyReportRow)) == 0
    assert call(app, path + "/confirm", c, draft)[0] == 403
    assert call(app, path + "/confirm", a, dict(draft, proposal=dict(draft["proposal"], severity=3)))[0] == 403
    status, written = call(app, path + "/confirm", a, draft)
    assert status == 200, written
    identifier = written["result"]["record_id"]
    assert call(app, path + "/confirm", a, draft)[1]["result"]["created"] is False
    assert identifier not in {row["id"] for row in call(app, path, c)[1]["reports"]}
    status, response = call(app, "/api/teacher/practice/verify", teacher, {
        "id": identifier, "verdict": "teacher_verified", "operation_id": uuid4().hex,
    })
    assert status == 200, response
    report = next(row for row in call(app, path, a)[1]["reports"] if row["id"] == identifier)
    assert report["status"] == "student_reported"
    assert report["feedback"]["verdict"] == "teacher_verified"


def test_ambiguous_tenant_blocks_legacy_resource_data(app):
    a, teacher = login(app, "student_a"), login(app, "teacher_a")
    task = active_task(app, a)
    status, written = book(app, a, task)
    assert status == 200, written
    identifier = written["result"]["record_id"]
    with app.Session() as session:
        session.add(EnrollmentRow(user_id="unrelated", class_id="C1-SYN", tenant_id="OTHER", role="student"))
        session.commit()
    assert call(app, "/api/student/bookings", a)[1]["bookings"] == []
    assert call(app, "/api/student/bookings/equipment", a)[1]["equipment"] == []
    assert call(app, "/api/teacher/practice/approve", teacher,
                {"booking_id": identifier, "decision": "approved"})[0] == 403


def test_equipment_in_maintenance_is_blocked_before_and_during_create(app):
    a, teacher = login(app, "student_a"), login(app, "teacher_a")
    task = active_task(app, a)
    status, repaired = call(app, "/api/booking/repair", teacher, {
        "equipment_id": "EQ-SYN-BUS-001", "description": "仿真检修记录",
    })
    assert status == 200, repaired
    path = "/api/student/bookings/availability?resource_id=EQ-SYN-BUS-001&date=2030-04-02&start=09:00&end=10:00"
    assert call(app, path, a)[1]["reason"] == "resource_in_maintenance"
    status, result = book(app, a, task)
    assert status == 400 and result["detail"]["reason_code"] == "resource_in_maintenance"
