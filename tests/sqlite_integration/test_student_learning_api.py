import json

import pytest
from sqlalchemy import select

from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD
from src.persistence.models import CourseProjectRow, EnrollmentRow, LessonRow


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    server = V2Application(str(tmp_path / "core.db"), str(tmp_path / "checkpoint.db"),
                           str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(server.Session)
    return server


def _call(app, path, cookie="", data=None):
    method = "GET" if data is None else "POST"
    body = b"" if data is None else json.dumps(data).encode()
    status, headers, response = app.dispatch(method, path, {"Cookie": cookie}, body)
    return status, headers, json.loads(response)


def _login(app, username):
    status, headers, _ = _call(app, "/api/auth/login", data={
        "username": username, "password": SEED_PASSWORD,
    })
    assert status == 200
    return "; ".join(value.split(";", 1)[0] for value in headers["Set-Cookie"])


def test_student_learning_matches_personal_tasks_not_classmates(app):
    a, c = _login(app, "student_a"), _login(app, "student_c")
    home = "/api/student/learning/home"
    status, _, own = _call(app, home, a)
    assert status == 200
    assert own["class_ids"] == ["C1-SYN"]
    assert own["progress"] == {"total": 7, "submitted": 1, "claimed": 1}
    assert len(own["courses"]) == 3
    course_path = "/api/student/courses/" + own["resume"]["project_id"]
    status, _, payload = _call(app, course_path, a)
    assert status == 200
    lessons = payload["course"]["lessons"]
    assert [lesson["task"]["state"] for lesson in lessons] == ["submitted", "claimed", "not_started"]
    assert own["resume"]["lesson_id"] == lessons[1]["lesson_id"]
    status, _, same_class = _call(app, home + "?user_id=U-STUD-A", c)
    assert status == 200
    assert same_class["progress"] == {"total": 7, "submitted": 0, "claimed": 0}
    assert same_class["resume"] is None
    status, _, other_detail = _call(app, course_path, c)
    assert status == 200
    assert all(lesson["task"]["state"] == "not_started" for lesson in other_detail["course"]["lessons"])


def test_learner_scope_empty_and_http_errors(app):
    a, b = _login(app, "student_a"), _login(app, "student_b")
    base = "/api/student/courses"
    _, _, courses = _call(app, base, b)
    path = base + "/" + courses["courses"][0]["project_id"]
    assert _call(app, path, a)[0] == 403
    assert _call(app, base + "/missing", a)[0] == 404
    assert _call(app, base + "/invalid!", a)[0] == 400
    assert _call(app, base)[0] in (401, 403)
    teacher = _login(app, "teacher_a")
    assert _call(app, base, teacher)[0] == 403
    empty = _login(app, "student_empty")
    assert _call(app, base, empty)[2]["courses"] == []


def test_cross_tenant_and_unpublished_lesson_are_excluded(app):
    a = _login(app, "student_a")
    with app.Session() as session:
        project = session.scalar(select(CourseProjectRow).where(CourseProjectRow.course_code == "ROB-201"))
        project_id = project.project_id
        session.add_all([
            LessonRow(lesson_id="LS-DRAFT", project_id=project_id, class_id=project.class_id,
                      title="Not published", tenant_id=project.tenant_id, created_at="2026-01-01"),
            CourseProjectRow(project_id="CP-OTHER", title="Other tenant", tenant_id="TEN-OTHER",
                             class_id=project.class_id, created_at="2026-01-01"),
        ])
        session.commit()
    base = "/api/student/courses"
    assert _call(app, base + "/CP-OTHER", a)[0] == 404
    assert len(_call(app, base + "/" + project_id, a)[2]["course"]["lessons"]) == 3
    with app.Session() as session:
        enrollment = session.scalar(select(EnrollmentRow).where(EnrollmentRow.user_id == "U-STUD-A"))
        session.delete(enrollment)
        session.commit()
    assert _call(app, base, a)[2]["courses"] == []
