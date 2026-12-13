import json

import pytest
from sqlalchemy import select, text

from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD
from src.persistence.db import make_engine
from src.persistence.learning_models import ReadingRow
from src.persistence.models import LessonRow
from src.persistence.migrate import current_revision, upgrade


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    server = V2Application(str(tmp_path / "core.db"), str(tmp_path / "checkpoint.db"),
                           str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(server.Session)
    return server


def _call(app, method, path, session=None, body=None, *, csrf=True):
    headers = {"Cookie": session[0]} if session else {}
    if session and csrf:
        headers["X-CSRF-Token"] = session[1]
    status, headers, raw = app.dispatch(method, path, headers, json.dumps(body).encode() if body is not None else b"")
    return status, headers, json.loads(raw)


def _login(app, username):
    status, headers, _ = _call(app, "POST", "/api/auth/login",
                              body={"username": username, "password": SEED_PASSWORD})
    assert status == 200
    cookies = [value.split(";", 1)[0] for value in headers["Set-Cookie"]]
    return "; ".join(cookies), next(value.split("=", 1)[1] for value in cookies if value.startswith("v2_csrf="))


def _chapters(app, session, code):
    _, _, result = _call(app, "GET", "/api/student/courses", session)
    project = next(item for item in result["courses"] if item["course_code"] == code)
    _, _, result = _call(app, "GET", "/api/student/courses/" + project["project_id"], session)
    return result["course"]["lessons"]


def _room(lesson):
    return "/api/student/lessons/" + lesson["lesson_id"] + "/learning"


def test_courseware_private_state_and_latest_bookmark(app):
    a, c = _login(app, "student_a"), _login(app, "student_c")
    first, second, _ = _chapters(app, a, "ROB-201")
    first_room, second_room = _room(first), _room(second)
    _, headers, opened = _call(app, "GET", first_room, a)
    assert headers["Cache-Control"] == "private, no-store"
    assert opened["reading"]["revision"] == 0 and len(opened["pages"]) == 3
    assert opened["materials"][0]["title"] == "工位检查记录模板"
    status, _, saved = _call(app, "PUT", first_room + "/reading", a,
                             {"page": 2, "revision": 0, "note": "我的工位记录"})
    assert status == 200 and saved["reading"]["notes"] == {"2": "我的工位记录"}
    assert saved["reading"]["visited"] == [1, 2] and not saved["reading"]["completed"]
    status, _, done = _call(app, "PUT", first_room + "/reading", a, {"page": 3, "revision": 1})
    assert status == 200 and done["reading"]["completed"]
    status, _, other = _call(app, "GET", first_room, c)
    assert status == 200 and other["reading"] == opened["reading"]
    assert _call(app, "PUT", second_room + "/reading", a, {"page": 2, "revision": 0})[0] == 200
    _, _, home = _call(app, "GET", "/api/student/learning/home", a)
    assert home["resume"]["lesson_id"] == second["lesson_id"] and home["resume"]["page"] == 2
    with app.Session() as session:
        rows = session.scalars(select(ReadingRow)).all()
        assert len(rows) == 2
        assert {row.user_id for row in rows} == {"U-STUD-A"}


def test_courseware_conflict_replay_and_note_removal(app):
    a = _login(app, "student_a")
    first = _chapters(app, a, "ROB-201")[0]
    write = _room(first) + "/reading"
    update = {"page": 2, "revision": 0, "note": "保存一次"}
    _, _, won = _call(app, "PUT", write, a, update)
    status, _, replay = _call(app, "PUT", write, a, update)
    assert status == 200 and replay == won
    status, _, lost = _call(app, "PUT", write, a, {"page": 3, "revision": 0, "note": "旧浏览器"})
    assert status == 409 and lost["reading"] == won["reading"]
    status, _, removed = _call(app, "PUT", write, a, {"page": 2, "revision": 1, "note": ""})
    assert status == 200 and removed["reading"]["notes"] == {}


def test_courseware_auth_csrf_and_missing_deck(app):
    a, b = _login(app, "student_a"), _login(app, "student_b")
    b_lesson = _chapters(app, b, "ROB-202")[0]
    assert _call(app, "GET", _room(b_lesson), a)[0] == 403
    assert _call(app, "PUT", _room(b_lesson) + "/reading", a, {"page": 2, "revision": 0})[0] == 403
    chapter = _chapters(app, a, "ROB-201")[0]
    assert _call(app, "PUT", _room(chapter) + "/reading", a, {"page": 2, "revision": 0}, csrf=False)[0] == 403
    assert _call(app, "PUT", _room(chapter) + "/reading", a, {"page": 99, "revision": 0})[0] == 400
    assert _call(app, "PUT", _room(chapter) + "/reading", a, {"page": True, "revision": 0})[0] == 400
    no_deck = _chapters(app, a, "PLC-103")[0]
    assert _call(app, "GET", _room(no_deck), a)[2]["pages"] == []
    assert _call(app, "PUT", _room(no_deck) + "/reading", a, {"page": 1, "revision": 0})[0] == 404


def test_sqlite_courseware_migration_preserves_prior_data(tmp_path):
    url = "sqlite:///" + (tmp_path / "old.db").as_posix()
    assert upgrade("core", url, "c8f1a3e60b72") == "c8f1a3e60b72"
    engine = make_engine(url)
    with engine.begin() as connection:
        connection.execute(text("insert into enrollments(user_id,class_id,role,tenant_id)"
                                " values ('existing','class','student','tenant')"))
    assert upgrade("core", url) == "b2d6e71fa430"
    assert current_revision("core", url) == "b2d6e71fa430"
    with engine.connect() as connection:
        assert connection.scalar(text("select user_id from enrollments")) == "existing"
        assert connection.scalar(text("select count(*) from learning_reading")) == 0
    engine.dispose()
    fresh_url = "sqlite:///" + (tmp_path / "fresh.db").as_posix()
    assert upgrade("core", fresh_url) == "b2d6e71fa430"
