# -*- coding: utf-8 -*-
"""Round-7: teacher-side SAFETY-PRIORITY queue + HTTP multi-turn.

Why this file exists: Round 6 escalates a possible device incident into the
ANOMALY channel. That is only half the promise - if the teacher view is a flat
time-ordered list, a severity=3 smoke report is buried under dozens of routine
EQUIPMENT rows and "alert the teacher first" stays a slogan.

What is asserted here:
  * ordering is SAFETY first, then severity desc, then newest;
  * only a teacher whose class scope contains the class may read;
  * a student / a teacher scoped elsewhere gets FAIL_AUTHZ (never an empty 200);
  * status stays student_reported even after an explicit teacher verification;
  * the queue never exposes a plaintext reporter id;
  * HTTP: GET /api/anomaly/queue + POST /api/agent/turn mode="turn".

No network, no paid API, SQLite LOCAL SUBSTITUTE (real PostgreSQL still open).
"""
import json
import os
import sys
import threading
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.api.app import V2Application, make_server
from src.business import (AnomalyService, init_db, make_engine, make_session_factory,
                          seed_business)
from src.business.seed import SYN_BUS, synthetic_contexts
from src.contracts import ContractError, FailCode

TEACHER = {"X-Session-Token": "demo-teacher-1"}
STUDENT = {"X-Session-Token": "demo-student-a"}


def _service(tmp_path):
    eng = make_engine("sqlite:///" + str(tmp_path / "bus.db").replace(chr(92), "/"))
    init_db(eng, seed_business)
    return AnomalyService(make_session_factory(eng))


def _commit(svc, ctx, category, severity, desc):
    prop = svc.build_anomaly_proposal(ctx, {
        "reporter_run_id": SYN_BUS["run_a"] if "run_a" in SYN_BUS else "TR-SYN-BUS-A",
        "category": category, "severity": severity, "description": desc,
        "image_ref": "", "extracted_features": None})
    out = svc.commit_anomaly(ctx, prop, "CONFIRM")
    assert out is not None and out.created is True
    return prop, out


def test_Q1_queue_orders_safety_then_severity(tmp_path):
    svc = _service(tmp_path)
    c = synthetic_contexts()
    _commit(svc, c["student_a"](), "EQUIPMENT", 3, "夹具轻微松动（合成）")
    _commit(svc, c["student_a"](), "SAFETY", 2, "上电时有焦味（合成）")
    _commit(svc, c["student_a"](), "SAFETY", 3, "三号机冒烟（合成）")
    _commit(svc, c["student_a"](), "PROCESS", 1, "流程步骤顺序不清（合成）")
    q = svc.list_safety_queue(c["teacher_c1"](), SYN_BUS["class_1"])
    assert [r["category"] for r in q[:2]] == ["SAFETY", "SAFETY"]
    assert [r["severity"] for r in q[:2]] == [3, 2]
    # non-SAFETY rows come after, still severity desc
    assert [r["category"] for r in q[2:]] == ["EQUIPMENT", "PROCESS"]


def test_Q2_student_and_wrong_scope_are_refused(tmp_path):
    svc = _service(tmp_path)
    c = synthetic_contexts()
    _commit(svc, c["student_a"](), "SAFETY", 3, "冒烟（合成）")
    for ctx in (c["student_a"](), c["teacher_wrong_scope"](), c["student_a_wrong_scope"]()):
        with pytest.raises(ContractError) as ei:
            svc.list_safety_queue(ctx, SYN_BUS["class_1"])
        assert ei.value.fail_code == FailCode.FAIL_AUTHZ


def test_Q3_status_stays_student_reported_after_teacher_verification(tmp_path):
    svc = _service(tmp_path)
    c = synthetic_contexts()
    _commit(svc, c["student_a"](), "SAFETY", 3, "冒烟（合成）")
    before = svc.list_safety_queue(c["teacher_c1"](), SYN_BUS["class_1"])
    assert before[0]["status"] == "student_reported"
    assert before[0]["verified"] is False
    svc.verify_anomaly(c["teacher_c1"](), {
        "class_id": SYN_BUS["class_1"], "report_id": before[0]["record_id"],
        "verdict": "teacher_verified", "operation_id": "OP-SYN-BUS-V1"})
    after = svc.list_safety_queue(c["teacher_c1"](), SYN_BUS["class_1"])
    assert after[0]["status"] == "student_reported", "F09: never auto-upgraded"
    assert after[0]["claim_status"] == "student_reported"
    assert after[0]["verified"] is True


def test_Q4_queue_has_no_plaintext_reporter_id(tmp_path):
    svc = _service(tmp_path)
    c = synthetic_contexts()
    _commit(svc, c["student_a"](), "SAFETY", 2, "焦味（合成）")
    q = svc.list_safety_queue(c["teacher_c1"](), SYN_BUS["class_1"])
    blob = json.dumps(q, ensure_ascii=False)
    assert SYN_BUS["student_a"] not in blob
    assert q[0]["reporter_hash"] and len(q[0]["reporter_hash"]) == 12


@pytest.fixture()
def server(tmp_path):
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def test_Q5_http_queue_ok_for_teacher_and_403_otherwise(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as cl:
        svc = app.extended.anomaly
        bctx = app.extended._bctx(app.resolve({"X-Session-Token": "demo-student-a"}))
        _commit(svc, bctx, "SAFETY", 3, "三号机冒烟（合成，HTTP 用例）")
        ok = cl.get("/api/anomaly/queue?class_id=C1-SYN", headers=TEACHER)
        assert ok.status_code == 200
        body = ok.json()
        assert body["count"] >= 1 and body["queue"][0]["category"] == "SAFETY"
        assert body["queue"][0]["status"] == "student_reported"
        # student -> 403 FAIL_AUTHZ, not an empty 200
        bad = cl.get("/api/anomaly/queue?class_id=C1-SYN", headers=STUDENT)
        assert bad.status_code == 403
        assert bad.json()["fail_code"] == "FAIL_AUTHZ"
        # teacher scoped to C1 asking for C2 -> 403 too
        wrong = cl.get("/api/anomaly/queue?class_id=C2-SYN", headers=TEACHER)
        assert wrong.status_code == 403


def test_Q6_http_agent_turn_supports_multi_turn_on_one_thread(server):
    """mode="turn" is a new message on the SAME thread; the checkpoint carries context."""
    base, app = server
    with httpx.Client(base_url=base, timeout=20) as cl:
        r1 = cl.post("/api/agent/turn", headers=STUDENT,
                     json={"mode": "start", "thread_id": "Q6",
                           "message": "今天要做什么"}).json()
        assert r1["ok"] and r1["intent"] == "ASK_TODAY_TASK"
        r2 = cl.post("/api/agent/turn", headers=STUDENT,
                     json={"mode": "turn", "thread_id": "Q6",
                           "message": "那第二步怎么理解"}).json()
        assert r2["ok"] and r2["intent"] == "ASK_STEP_KNOWLEDGE"
        assert r2["difficulty_count"] == 0
        # an unknown mode is a schema error, not a silent start
        bad = cl.post("/api/agent/turn", headers=STUDENT,
                      json={"mode": "restart", "thread_id": "Q6", "message": "x"})
        assert bad.status_code == 400
        assert bad.json()["fail_code"] == "FAIL_SCHEMA"

def test_Q7_default_gui_router_promotes_hard_safety_phrase(server):
    """The GUI default has NO model. A hard safety phrase must still be
    escalated by server rules - and still wait for human confirmation."""
    base, app = server
    with httpx.Client(base_url=base, timeout=20) as cl:
        r1 = cl.post("/api/agent/turn", headers=STUDENT,
                     json={"mode": "start", "thread_id": "Q7",
                           "message": "现在还有焦味，帮我上报"}).json()
        assert r1["ok"]
        assert r1["intent"] == "REQUEST_DIFFICULTY", "server keyword promoted it"
        assert r1["write_kind"] == "anomaly"
        assert r1["next"] == ["human_confirm"], "promotion never skips confirmation"
        assert r1["anomaly_report_count"] == 0
        assert r1["interrupt_value"]["category"] == "SAFETY"
        r2 = cl.post("/api/agent/turn", headers=STUDENT,
                     json={"mode": "resume", "thread_id": "Q7",
                           "confirm_action": "CONFIRM"}).json()
        assert r2["ok"] and r2["created"] is True
        assert r2["anomaly_report_count"] == 1
        q = cl.get("/api/anomaly/queue?class_id=C1-SYN", headers=TEACHER).json()
        assert q["count"] == 1 and q["queue"][0]["category"] == "SAFETY"


def test_Q8_study_question_with_soft_term_stays_difficulty(server):
    """A pure learning question mentioning a soft term (急停) must NOT escalate."""
    base, app = server
    with httpx.Client(base_url=base, timeout=20) as cl:
        r = cl.post("/api/agent/turn", headers=STUDENT,
                    json={"mode": "start", "thread_id": "Q8",
                          "message": "第二步上电时急停按钮位置与操作顺序仍不清楚"}).json()
        assert r["ok"]
        assert r["write_kind"] == "difficulty"
        assert r["anomaly_report_count"] == 0
