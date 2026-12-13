import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD
from src.contracts.identity import TrustedContext
from src.persistence.models import AuditRecordRow, LessonRow, TaskClaimRow
from src.tasks.review import ReviewService


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    app = V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(app.Session)
    return app


def call(app, path, token="", data=None):
    status, _, body = app.dispatch("GET" if data is None else "POST", path, {"X-Session-Token": token},
                                   json.dumps(data).encode() if data is not None else b"")
    return status, json.loads(body)


def login(app, name):
    status, output = call(app, "/api/auth/login", data={"username": name, "password": SEED_PASSWORD})
    assert status == 200
    return output["token"]


def test_roster_can_add_same_tenant_student_once(app):
    teacher, other, student = [login(app, name) for name in ("teacher_a", "teacher_b", "student_a")]
    roster = "/api/teacher/classes/C1-SYN/students"
    enroll = "/api/teacher/classes/C1-SYN/enrollments"
    assert call(app, roster, teacher)[0] == 200
    assert call(app, roster, other)[0] == 403
    assert call(app, roster, student)[0] == 403
    assert call(app, enroll, other, {"username": "student_empty"})[0] == 403
    assert call(app, enroll, teacher, {"username": "student_empty"})[0] == 201
    assert call(app, enroll, teacher, {"username": "student_empty"})[1]["created"] is False
    assert "student_empty" in {row["name"] for row in call(app, roster, teacher)[1]["students"]}
    with app.Session() as s:
        assert len(s.scalars(select(AuditRecordRow).where(AuditRecordRow.action == "TEACHER_ENROLL_STUDENT")).all()) == 1


def test_courseware_publish_is_explicit_and_stale_edits_are_rejected(app):
    teacher, other, student = [login(app, name) for name in ("teacher_a", "teacher_b", "student_a")]
    with app.Session() as s:
        lesson = s.scalar(select(LessonRow).where(LessonRow.title == "工作站与安全规范"))
        lid = lesson.lesson_id
    edit = f"/api/teacher/lessons/{lid}/courseware"
    read = f"/api/student/lessons/{lid}/learning"
    assert call(app, edit, other)[0] == 403
    assert call(app, edit, student)[0] == 403
    original = call(app, read, student)[1]["pages"]
    draft = {"revision": 0, "source": "教师自编仿真课件", "pages": [
        {"title": "校内实训课件", "lead": "按实训流程登记。", "points": ["核对工位"]}], "materials": []}
    assert call(app, edit, teacher, draft)[1]["revision"] == 1
    assert call(app, edit, teacher, draft)[0] == 409
    assert call(app, read, student)[1]["pages"] == original
    assert call(app, edit + "/publish", teacher, {"revision": 1})[0] == 200
    assert call(app, edit + "/publish", teacher, {"revision": 1})[0] == 200
    assert call(app, read, student)[1]["pages"] == draft["pages"]
    with app.Session() as s:
        actions = s.scalars(select(AuditRecordRow.action).where(
            AuditRecordRow.action.in_(["TEACHER_SAVE_COURSEWARE", "TEACHER_PUBLISH_COURSEWARE"]))).all()
        assert sorted(actions) == ["TEACHER_PUBLISH_COURSEWARE", "TEACHER_SAVE_COURSEWARE"]


def test_review_readback_is_student_owned_and_tenant_scoped(app):
    teacher, student, member, other = [login(app, name) for name in
        ("teacher_a", "student_a", "student_c", "teacher_b")]
    queue = "/api/teacher/workbench?class_id=C1-SYN"
    rows = call(app, queue, teacher)[1]["submissions"]
    assert rows
    row = rows[0]
    assert call(app, queue, other)[0] == 403
    body = {"operation_id": uuid4().hex, "items": [{"claim_id": row["claim_id"],
        "verdict": "verified", "comment": "实训记录完整"}]}
    alien = TrustedContext.from_session("staff", "teacher", "OTHER", ["C1-SYN"], "trace", "request")
    out = ReviewService(app.Session).submit_batch(alien, body["items"], operation_id=uuid4().hex)
    assert out["items"][0]["result"] == "permission_denied"
    assert call(app, "/api/teacher/reviews/batch", teacher, body)[1]["items"][0]["result"] == "success"
    link = f'/api/student/tasks/{row["version"]}/review'
    assert call(app, link, student)[1]["review"] == {"verdict": "verified", "comment": "实训记录完整"}
    assert call(app, link, member)[1]["review"] is None


def test_teacher_assistant_plan_is_read_only_until_approval(app):
    teacher = login(app, "teacher_a")
    with app.Session() as s:
        lesson_id = s.scalar(select(LessonRow.lesson_id).where(LessonRow.title == "工作站与安全规范"))
    from src.business.models import BookingRow
    with app.extended.Session() as s:
        count = len(s.scalars(select(BookingRow.booking_id)).all())
    status, response = call(app, "/api/teacher/goal/propose", teacher, {
        "class_id": "C1-SYN", "lesson_id": lesson_id, "date": "2030-04-10",
        "start": "09:00", "end": "10:00", "purpose": "夹具检查课程排期",
    })
    assert status == 200 and response["proposal"], response
    proposal = response["proposal"]
    _, plan = call(app, "/api/teacher/plans", teacher, {"lesson_id": lesson_id, "title": proposal["summary"]})
    plan_id = plan["plan_id"]
    _, revision = call(app, f"/api/teacher/plans/{plan_id}/revisions", teacher, {
        "lesson_id": lesson_id, "summary": proposal["summary"], "evidence_refs": proposal["evidence_refs"],
        "resource_holds": [{k: row[k] for k in ("resource_id", "date", "start", "end")} for row in proposal["holds"]],
    })
    with app.extended.Session() as s:
        assert len(s.scalars(select(BookingRow.booking_id)).all()) == count
    status, receipt = call(app, "/api/teacher/goal/approve", teacher, {
        "plan_id": plan_id, "revision_no": revision["revision_no"], "operation_id": uuid4().hex,
    })
    assert status == 201 and receipt["committed"], receipt
    with app.extended.Session() as s:
        assert len(s.scalars(select(BookingRow.booking_id)).all()) == count + 1
