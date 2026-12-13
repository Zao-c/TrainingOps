import json
from uuid import uuid4

import pytest

from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD
from src.persistence.learning_models import CoursewareRow
from src.contracts.identity import TrustedContext
from src.teaching.course_assistant import scoped_thread


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    monkeypatch.setenv("V2_ENV", "development")
    value = V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                          str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(value.Session)
    return value


def call(app, path, token="", body=None):
    action = "GET" if body is None else "POST"
    status, _, raw = app.dispatch(action, path, {"X-Session-Token": token},
                                  json.dumps(body).encode() if body is not None else b"")
    return status, json.loads(raw)


def login(app, username):
    status, data = call(app, "/api/auth/login", body={"username": username, "password": SEED_PASSWORD})
    assert status == 200
    return data["token"]


def lessons(app, token, course_code):
    _, response = call(app, "/api/student/courses", token)
    project = next(course for course in response["courses"] if course["course_code"] == course_code)
    _, detail = call(app, "/api/student/courses/" + project["project_id"], token)
    return detail["course"]["lessons"]


def classroom_turn(app, token, lesson_id, message, *, thread_id=None, mode="start"):
    return call(app, "/api/agent/turn", token, {
        "mode": mode, "thread_id": thread_id or uuid4().hex,
        "message": message, "lesson_id": lesson_id,
    })


def citation_path(lesson_id, citation):
    return "/api/student/lessons/" + lesson_id + "/learning/citations/" + citation["chunk_id"]


def test_courseware_scope_question_matrix_and_followup(app):
    token = login(app, "student_a")
    first, second, _ = lessons(app, token, "ROB-201")
    thread = uuid4().hex
    for question, expected in (
        ("请解释上机前安全检查", "HIT"),
        ("介绍工位检查记录模板", "HIT"),
        ("讲讲", "CLARIFY"),
        ("具体一点", "CLARIFY"),
        ("请解释火星的卫星", "MISS_NO_MATCH"),
        ("液压泵密封结构是什么", "MISS_NO_MATCH"),
    ):
        status, turn = classroom_turn(app, token, first["lesson_id"], question)
        assert status == 200, turn
        assert turn["retrieval_status"] == expected, (question, turn)
        assert bool(turn["rag_citations"]) == (expected == "HIT"), (question, turn)
    status, turn = classroom_turn(app, token, first["lesson_id"], "请解释上机前安全检查", thread_id=thread)
    assert status == 200 and "确认安全区内无人" in turn["answer"]
    assert turn["rag_task_version_id"] == first["task"]["version_id"]
    refs = turn["rag_citations"]
    assert refs[0]["locator"] == "第 2 页"
    status, response = call(app, citation_path(first["lesson_id"], refs[0]), token)
    assert status == 200 and response["citation"]["position"] == 2
    status, follow = classroom_turn(app, token, first["lesson_id"], "具体一点", thread_id=thread, mode="turn")
    assert status == 200 and follow["rag_citations"] == refs
    assert len(follow["answer"]) > len(turn["answer"])
    _, today = classroom_turn(app, token, first["lesson_id"], "这节课的任务是什么？")
    assert first["task"]["version_id"] in today["answer"]
    status, _ = classroom_turn(app, token, second["lesson_id"], "具体一点", thread_id=thread, mode="turn")
    assert status == 404
    status, response = classroom_turn(app, token, second["lesson_id"], "请解释记录关键点与动作")
    assert status == 200 and response["rag_citations"][0]["title"] == "记录关键点与动作"


def test_course_assistant_authorization_old_source_and_threads(app):
    a, b, c = (login(app, user) for user in ("student_a", "student_b", "student_c"))
    lesson_id = lessons(app, a, "ROB-201")[0]["lesson_id"]
    version = lessons(app, a, "ROB-201")[0]["task"]["version_id"]
    thread = uuid4().hex
    _, turn = classroom_turn(app, a, lesson_id, "请解释上机前安全检查", thread_id=thread)
    url = citation_path(lesson_id, turn["rag_citations"][0])
    assert call(app, url, b)[0] == 403
    assert classroom_turn(app, b, lesson_id, "请解释上机前安全检查")[0] == 403
    assert classroom_turn(app, c, lesson_id, "具体一点", thread_id=thread, mode="turn")[0] == 404
    a_ctx = TrustedContext.from_session("U-STUD-A", "student", "TEN-SYN", ["C1-SYN"], "t", "r")
    assert call(app, "/api/agent/turn", c, {
        "mode": "turn", "thread_id": scoped_thread(a_ctx, lesson_id, version, thread), "message": "具体一点",
    })[0] == 403
    with app.Session() as session:
        deck = session.get(CoursewareRow, lesson_id)
        pages = list(deck.pages)
        pages[1] = dict(pages[1], title="新的工位检查页")
        deck.pages = pages
        session.commit()
    assert call(app, url, a)[0] == 404
    assert classroom_turn(app, a, lesson_id, "具体一点", thread_id=thread, mode="turn")[1]["rag_citations"] == []


def test_confirm_write_uses_the_selected_lessons_own_run(app):
    from sqlalchemy import func, select
    from src.persistence.models import DifficultyRecordRow
    a = login(app, "student_a")
    c = login(app, "student_c")
    first, second, _ = lessons(app, a, "ROB-201")
    thread = uuid4().hex

    def count():
        with app.Session() as session:
            return session.scalar(select(func.count()).select_from(DifficultyRecordRow))

    previous = count()
    status, proposed = classroom_turn(app, a, second["lesson_id"], "第二步还不会，帮我记录一下", thread_id=thread)
    assert status == 200 and proposed["interrupt_value"]["kind"] == "HUMAN_CONFIRM_REQUIRED"
    assert count() == previous
    payload = {"mode": "resume", "thread_id": thread, "lesson_id": second["lesson_id"], "confirm_action": "CONFIRM"}
    assert call(app, "/api/agent/turn", c, payload)[0] == 404
    assert call(app, "/api/agent/turn", a, dict(payload, lesson_id=first["lesson_id"]))[0] == 404
    status, committed = call(app, "/api/agent/turn", a, payload)
    assert status == 200 and committed["readback_found"] is True
    assert count() == previous + 1


def test_course_assistant_marks_a_degraded_model(app):
    from src.contracts import Intent

    class FailedModel:
        def classify_with_meta(self, message):
            return Intent.UNKNOWN, {"degraded": True, "reason": "http_401", "http_status": 401}

    app.core.agent.router_factory = FailedModel
    app.core.agent.router_mode = "real_model"
    token = login(app, "student_a")
    first = lessons(app, token, "ROB-201")[0]["lesson_id"]
    status, answer = classroom_turn(app, token, first, "请解释上机前安全检查")
    assert status == 200 and answer["router_degraded"] is True
    assert answer["failure_kind"] == "ROUTER_DEGRADED" and answer["rag_citations"] == []


@pytest.mark.parametrize("selection,mode,status", [
    ([2, 3], "courseware_model_extract", "REAL_MODEL"),
    ([900], "courseware_extract", "DEGRADED"),
])
def test_course_model_selects_only_verified_lines(app, tmp_path, selection, mode, status):
    from src.agent.model_router import RealModelRouter

    credential = tmp_path / "fake-key.json"
    credential.write_text('{"providers":{"deepseek":{"api_key":"test-only"}}}', encoding="utf-8")
    requests = []

    def complete(method, url, key, payload, timeout):
        requests.append(payload)
        choice = ({"finish_reason": "tool_calls", "message": {"tool_calls": [
            {"function": {"name": "ASK_STEP_KNOWLEDGE", "arguments": "{}"}}
        ]}} if "tools" in payload else
                  {"finish_reason": "stop", "message": {
                      "content": json.dumps({"lines": selection})}})
        return 200, json.dumps({"choices": [choice], "usage": {"total_tokens": 7}})

    app.core.agent.router_factory = lambda: RealModelRouter(
        str(credential), http_call=complete, course_answers=True)
    app.core.agent.router_mode = "real_model"
    a, b = (login(app, user) for user in ("student_a", "student_b"))
    first = lessons(app, a, "ROB-201")[0]["lesson_id"]
    assert classroom_turn(app, b, first, "请解释上机前安全检查")[0] == 403
    assert requests == []
    code, answer = classroom_turn(app, a, first, "请解释上机前安全检查")
    assert code == 200
    assert answer["model_status"] == status and answer["answer_mode"] == mode
    assert answer["answer_model_calls"][0]["usage"] == {"total_tokens": 7}
    assert len(requests) == 2 and "tools" not in requests[1]
    assert answer["rag_citations"][0]["locator"] == "第 2 页"
    assert "确认安全区内无人" in answer["answer"]
    if status == "DEGRADED":
        assert answer["answer"].startswith("DEGRADED")
        assert answer["answer_model_calls"][0]["reason"] == "invalid_or_empty_source_selection"
    else:
        assert "核对设备和工具的完好状态" in answer["answer"]
