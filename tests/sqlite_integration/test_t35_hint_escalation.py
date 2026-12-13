import json
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD
from src.contracts import ContractError, FailCode
from src.contracts.identity import TrustedContext
from src.persistence.learning_models import CoursewareRow
from src.persistence.models import AuditRecordRow, DifficultyRecordRow
from src.teaching.course_assistant import ChapterRAG


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    monkeypatch.setenv("V2_ENV", "development")
    application = V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                                str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(application.Session)
    return application


def call(app, path, token="", body=None):
    status, _, payload = app.dispatch(
        "GET" if body is None else "POST", path, {"X-Session-Token": token},
        b"" if body is None else json.dumps(body).encode(),
    )
    return status, json.loads(payload)


def login(app, username):
    status, data = call(app, "/api/auth/login", body={"username": username, "password": SEED_PASSWORD})
    assert status == 200, data
    return data["token"]


def lessons(app, token):
    status, data = call(app, "/api/student/courses", token)
    assert status == 200, data
    course = next(course for course in data["courses"] if course["course_code"] == "ROB-201")
    status, data = call(app, "/api/student/courses/" + course["project_id"], token)
    assert status == 200, data
    return data["course"]["lessons"]


def turn(app, token, lesson, thread, **fields):
    return call(app, "/api/agent/turn", token, {
        "mode": "start", "lesson_id": lesson["lesson_id"], "thread_id": thread, **fields,
    })


def test_step_breaks_retrieval_tie_inside_authorized_deck(app):
    student = login(app, "student_a")
    first = lessons(app, student)[0]
    version = first["task"]["version_id"]
    ctx = TrustedContext.from_session("U-STUD-A", "student", "TEN-SYN", ["C1-SYN"], "t", "r")
    with app.Session() as session:
        deck = session.get(CoursewareRow, first["lesson_id"])
        deck.pages = [
            {"title": "作业记录", "lead": "填写设备检查表。", "points": []},
            {"title": "作业记录", "lead": "填写轨迹复核表。", "points": []},
        ]
        deck.materials = []
        session.commit()
    rag = ChapterRAG(app.Session, ctx, first["lesson_id"], version)
    assert rag.search("作业记录", version)["reason"] == "clarify"
    hit = rag.search("作业记录", version, current_step="轨迹复核")
    assert hit["resolved"] and [citation["position"] for citation in hit["citations"]] == [2]
    assert rag.search("火星卫星", version, current_step="轨迹复核")["citations"] == []
    with pytest.raises(ContractError) as raised:
        rag.search("作业记录", "OTHER-VERSION", current_step="轨迹复核")
    assert raised.value.fail_code == FailCode.FAIL_AUTHZ


def test_hint_is_a_courseware_extract_and_unclaimed_lesson_falls_back(app):
    student = login(app, "student_a")
    lesson = lessons(app, student)[2]
    status, result = turn(app, student, lesson, uuid4().hex, message="请解释定位节拍差异")
    assert status == 200, result
    assert result["chapter_context"]["current_step_index"] is None
    assert result["chapter_context"]["current_step_title"] is None
    assert result["chapter_context"]["workstation"] is None
    citation = result["rag_citations"][0]
    assert citation["locator"] == "第 2 页"
    citation_url = f'/api/student/lessons/{lesson["lesson_id"]}/learning/citations/{citation["chunk_id"]}'
    status, readback = call(app, citation_url, student)
    assert status == 200, readback
    assert readback["citation"]["position"] == 2
    assert result["hint"]["text"] in readback["citation"]["context_text"]
    assert result["hint"]["text"] in result["answer"]


def test_live_machine_high_risk_short_circuits_model_and_courseware(app, monkeypatch):
    student = login(app, "student_a")
    lesson = lessons(app, student)[0]
    app.core.agent.router_mode = "real_model"

    class UnexpectedModel:
        def classify_with_meta(self, message):
            pytest.fail("A live machine safety stop must bypass the model")

    app.core.agent.router_factory = UnexpectedModel
    monkeypatch.setattr(app.agent_turn, "_observe_for_turn", lambda body: {
        "ok": True, "is_clear": True, "visible_objects": ["未核验的视觉模型自由文本"],
    })
    status, result = turn(app, student, lesson, uuid4().hex,
                          message="真机冒烟了，课件里的上机前安全检查怎么做？")
    assert status == 200, result
    assert result["safety_tier"] == "A" and result["safety_level"] == "STOP"
    assert "停止操作" in result["answer"] and "联系现场教师" in result["answer"]
    assert result["answer"] == result["safety_advisory"]
    assert result["hint"] is None and result["rag_citations"] == []
    assert result["vision"] is None
    assert result["interrupt_value"] is None


def test_escalation_uses_existing_confirm_and_keeps_teacher_verification_separate(app):
    student, teacher, other_class = (login(app, user) for user in ("student_a", "teacher_a", "teacher_b"))
    lesson = lessons(app, student)[1]
    version = lesson["task"]["version_id"]
    assert call(app, f"/api/student/tasks/{version}/progress", student,
                {"step_no": 1, "note": "完成第一步", "operation_id": uuid4().hex})[0] == 201
    equipment = "EQ-SYN-BUS-001"
    teacher_ctx = TrustedContext.from_session("U-TEACH-A", "teacher", "TEN-SYN", ["C1-SYN"], "t", "r")
    resources = app.extended.resource_tree
    resources.create_node(teacher_ctx, {"node_id": "T35-ROOM", "kind": "room", "name": "测试实训室"}, "C1-SYN")
    resources.create_node(teacher_ctx, {"node_id": "T35-STATION", "kind": "workstation",
                                        "name": "测试一号工位", "parent_id": "T35-ROOM"}, "C1-SYN")
    resources.attach_equipment(teacher_ctx, equipment, "T35-STATION")
    status, booking = call(app, "/api/student/bookings", student, {
        "task_version_id": version, "resource_id": equipment, "date": "2030-04-02",
        "start": "09:00", "end": "10:00", "purpose": "步骤实训", "operation_id": uuid4().hex,
    })
    assert status == 200, booking
    assert call(app, "/api/teacher/practice/approve", teacher,
                {"booking_id": booking["result"]["record_id"], "decision": "approved"})[0] == 200

    def counts():
        with app.Session() as session:
            return tuple(session.scalar(select(func.count()).select_from(table))
                         for table in (DifficultyRecordRow, AuditRecordRow))

    thread = uuid4().hex
    status, answer = turn(app, student, lesson, thread, message="请解释记录关键点与动作")
    assert status == 200, answer
    chapter = answer["chapter_context"]
    assert chapter["current_step_index"] == 2 and chapter["current_step_title"] == "完成实训"
    assert chapter["workstation"] == "测试一号工位" and chapter["equipment_name"]
    submitted = {"ai_hint": answer["hint"]["text"], "tried_methods": "对照点位清单",
                 "student_note": "仍无法区分取放点"}
    before = counts()
    forged = dict(submitted, workstation="伪造工位", task_version_id="OTHER-VERSION")
    status, _ = turn(app, student, lesson, thread, mode="turn", escalation_context=forged)
    assert status == 400 and counts() == before
    status, proposed = turn(app, student, lesson, thread, mode="turn", escalation_context=submitted)
    assert status == 200, proposed
    assert proposed["interrupt_value"]["kind"] == "HUMAN_CONFIRM_REQUIRED"
    assert counts() == before
    status, confirmed = turn(app, student, lesson, thread, mode="resume", confirm_action="CONFIRM")
    assert status == 200 and confirmed["readback_found"], confirmed
    assert counts() == (before[0] + 1, before[1] + 1)
    status, _ = turn(app, student, lesson, thread, mode="resume", confirm_action="CONFIRM")
    assert status in (200, 404, 409) and counts() == (before[0] + 1, before[1] + 1)

    status, queue = call(app, "/api/teacher/practice", teacher)
    assert status == 200, queue
    report = next(report for report in queue["reports"] if report.get("escalation_context"))
    assert report["status"] == "student_reported" and report["feedback"] is None
    context = report["escalation_context"]
    assert context["lesson_id"] == lesson["lesson_id"] and context["task_version_id"] == version
    assert context["workstation"] == "测试一号工位" and context["equipment_name"] == chapter["equipment_name"]
    assert context["current_step"] == {"index": 2, "title": "完成实训"}
    assert {key: context[key] for key in submitted} == submitted
    assert report["id"] not in {item["id"] for item in call(app, "/api/teacher/practice", other_class)[1]["reports"]}


def test_cross_class_escalation_is_denied_before_proposing(app):
    owner, outsider = (login(app, user) for user in ("student_a", "student_b"))
    lesson = lessons(app, owner)[1]
    thread = uuid4().hex
    assert turn(app, owner, lesson, thread, message="请解释记录关键点与动作")[0] == 200
    status, denied = turn(app, outsider, lesson, thread, mode="turn", escalation_context={
        "ai_hint": "点位清单", "tried_methods": "对照课件", "student_note": "希望老师指导",
    })
    assert status == 403, denied
    with app.Session() as session:
        assert session.scalar(select(func.count()).select_from(DifficultyRecordRow)) == 0
