# -*- coding: utf-8 -*-
"""Round-5 (m02481) stubbed LOCAL SUBSTITUTE tests for multi-tool write routing.

NO network, NO paid API. A fake http_call / FakeRouter exercises the chain:
  model arguments -> route_meta.model_write -> node_exec_info.write_kind
  -> checkpoint -> same-named write node dispatch (difficulty | anomaly).

The REAL paid-API natural-language anomaly demo is scripts/demo_anomaly_nl.py;
these unit tests never claim to be a real-model or production acceptance.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from langgraph.types import Command

from src.contracts.enums import Intent
from src.persistence.seed import SYN
from src.agent import model_router as MR
from src.agent import write_router as WR
from src.agent.nodes import DeterministicRouter, make_route_intent
from src.agent.graph import build_graph
from src.agent.runner import make_runtime, make_anomaly_service
from src.agent.checkpointer import memory_checkpointer

CRED_TEXT = (
    '[model_providers.deepseek]\n'
    'base_url = "https://api.deepseek.com/"\n'
    'experimental_bearer_token = "sk-UNITTESTFAKEKEY0000000000"\n'
)


def _cred(tmp_path):
    p = tmp_path / "wr_cred.toml"
    p.write_text(CRED_TEXT, encoding="utf-8")
    return str(p)


def _body(name, arguments):
    inner = {"id": "call_1", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
    msg = {"role": "assistant", "content": "", "tool_calls": [inner]}
    return json.dumps({"choices": [{"message": msg, "finish_reason": "tool_calls"}]},
                      ensure_ascii=False)


class FakeRouter:
    """Deterministic stand-in exposing the real-model classify_with_meta contract."""
    def __init__(self, intent=Intent.REQUEST_DIFFICULTY, model_write=None,
                 degraded=False, tool_call="REQUEST_DIFFICULTY"):
        self.intent = intent
        self.model_write = model_write or {}
        self.degraded = degraded
        self.tool_call = tool_call

    def classify_with_meta(self, text):
        return self.intent, {"router_kind": "real_model_stub", "degraded": self.degraded,
                            "model_write": self.model_write,
                            "model_tool_call": self.tool_call,
                            "http_status": 200, "reason": ""}


def _state(message="第二步还不会，帮我记录"):
    return {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
            "task_version_id": SYN["task_version"], "evidence_refs": [],
            "pending_proposal": None, "error_code": None,
            "node_exec_info": {"user_message": message}}


def _auto_graph(tmp_path, router):
    biz = str(tmp_path / "wr_biz.db")
    runtime = make_runtime(biz, fresh=True)
    svc = make_anomaly_service(biz)
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=router,
                      write_kind="auto", anomaly_service=svc)
    return app, runtime, svc


def _iv(app, cfg):
    for task in app.get_state(cfg).tasks:
        for i in getattr(task, "interrupts", ()) or ():
            return i.value
    return None


# ---- 1. whitelist of model-supplied write SUBTYPE arguments -------------
def test_W1_sanitize_model_write_is_whitelisted():
    assert MR._sanitize_model_write("ASK_TODAY_TASK", {"write_kind": "anomaly"}) == {}
    assert MR._sanitize_model_write("REQUEST_DIFFICULTY", "not-a-dict") == {}
    assert MR._sanitize_model_write("REQUEST_DIFFICULTY", {}) == {"write_kind": "difficulty"}
    assert MR._sanitize_model_write(
        "REQUEST_DIFFICULTY", {"write_kind": "anomaly", "category": "EQUIPMENT", "severity": 9}
    ) == {"write_kind": "anomaly", "category": "EQUIPMENT", "severity": 3}
    # ROUND-6 BASELINE REVISION: an invalid/missing category must NOT demote a
    # possible incident to the difficulty channel (that silently hid the report).
    # It stays anomaly, the category falls back to OTHER, the severity is clamped;
    # a human still has to CONFIRM before anything is written.
    assert MR._sanitize_model_write(
        "REQUEST_DIFFICULTY", {"write_kind": "anomaly", "category": "DROP_ALL", "severity": 2}
    ) == {"write_kind": "anomaly", "category": "OTHER", "severity": 2}
    assert MR._sanitize_model_write(
        "REQUEST_DIFFICULTY", {"write_kind": "anomaly"}
    ) == {"write_kind": "anomaly", "category": "OTHER", "severity": 1}
    assert MR._sanitize_model_write(
        "REQUEST_DIFFICULTY", {"write_kind": "anomaly", "category": "SAFETY", "severity": -4}
    ) == {"write_kind": "anomaly", "category": "SAFETY", "severity": 1}


def test_W2_classify_parses_model_write(tmp_path):
    def fake(*a, **k):
        return 200, _body("REQUEST_DIFFICULTY",
                          {"write_kind": "anomaly", "category": "SAFETY", "severity": 2})
    r = MR.RealModelRouter(_cred(tmp_path), http_call=fake)
    intent, meta = r.classify_with_meta("上电时设备冒烟了，帮我登记")
    assert intent is Intent.REQUEST_DIFFICULTY
    assert meta["degraded"] is False
    assert meta["model_write"] == {"write_kind": "anomaly", "category": "SAFETY", "severity": 2}


# ---- 2. pure dispatch helpers -------------------------------------------
def test_W3_derive_write_kind_conservative():
    svc = object()
    ok = {"degraded": False, "model_write": {"write_kind": "anomaly"}}
    assert WR.derive_write_kind("REQUEST_DIFFICULTY", ok, svc) == "anomaly"
    # Only REQUEST_DIFFICULTY carries the write-argument schema, so a read-only
    # intent never has a model_write at all: it stays on the difficulty default.
    assert WR.derive_write_kind(
        "ASK_TODAY_TASK", {"degraded": False, "model_write": None}, svc) == "difficulty"
    assert WR.derive_write_kind("REQUEST_DIFFICULTY", {**ok, "degraded": True}, svc) == "difficulty"
    assert WR.derive_write_kind("REQUEST_DIFFICULTY", {"degraded": False}, svc) == "difficulty"
    assert WR.derive_write_kind("REQUEST_DIFFICULTY", ok, None) == "difficulty"


def test_W4_build_anomaly_payload_server_owns_run_id():
    state = {"training_run_id": SYN["run_a"],
             "node_exec_info": {"user_message": "设备冒烟了，登记一下"}}
    p = WR.build_anomaly_payload(state, {"model_write": {
        "write_kind": "anomaly", "category": "EQUIPMENT", "severity": 3}})
    assert set(p) == {"reporter_run_id", "category", "severity", "description",
                      "image_ref", "extracted_features"}  # exactly 6 AnomalyInput fields
    assert p["reporter_run_id"] == SYN["run_a"]        # server state, NEVER the model
    assert p["category"] == "EQUIPMENT" and p["severity"] == 3
    assert p["description"] == "设备冒烟了，登记一下"
    assert p["image_ref"] == "" and p["extracted_features"] is None
    assert not any(k in p for k in ("user_id", "role", "tenant_id", "class_scope_ids"))
    p2 = WR.build_anomaly_payload(state, {"model_write": {
        "write_kind": "anomaly", "category": "DROP_ALL", "severity": 99}})
    assert p2["category"] == "OTHER" and p2["severity"] == 3
    assert len(p2["description"]) <= 500


def test_W5_selected_write_kind_reads_checkpoint():
    svc = object()
    assert WR.selected_write_kind({"node_exec_info": {"write_kind": "anomaly"}}, svc) == "anomaly"
    assert WR.selected_write_kind({"node_exec_info": {}}, svc) == "difficulty"
    assert WR.selected_write_kind({"node_exec_info": {"write_kind": "bogus"}}, svc) == "difficulty"
    assert WR.selected_write_kind({"node_exec_info": {"write_kind": "anomaly"}}, None) == "difficulty"


# ---- 3. route_intent persists the decision into the 7th state field -----
def test_W6_route_intent_persists_write_kind_and_payload():
    router = FakeRouter(model_write={"write_kind": "anomaly", "category": "EQUIPMENT",
                                    "severity": 2})
    node = make_route_intent(router, object())
    patch = node(_state("夹具松动了，帮我上报"))
    nei = patch["node_exec_info"]
    assert patch["intent"] == Intent.REQUEST_DIFFICULTY.value
    assert nei["write_kind"] == "anomaly"
    assert nei["anomaly_payload"]["reporter_run_id"] == SYN["run_a"]
    assert nei["anomaly_payload"]["category"] == "EQUIPMENT"
    assert "user_id" not in nei and "role" not in nei


def test_W7_route_intent_degraded_falls_back_to_difficulty():
    router = FakeRouter(model_write={"write_kind": "anomaly"}, degraded=True)
    patch = make_route_intent(router, object())(_state())
    assert patch["node_exec_info"]["write_kind"] == "difficulty"
    assert "anomaly_payload" not in patch["node_exec_info"]


def test_W8_default_router_path_is_byte_identical():
    # DeterministicRouter + no anomaly_service -> no write_kind key at all (133 baseline).
    patch = make_route_intent(DeterministicRouter(), None)(_state())
    assert patch["intent"] == Intent.REQUEST_DIFFICULTY.value
    assert "write_kind" not in patch["node_exec_info"]
    assert "route_meta" not in patch["node_exec_info"]


# ---- 4. graph write_kind="auto": 4 SAME-NAMED nodes dispatch per turn ----
def test_W9_auto_anomaly_interrupt_then_confirm_writes_only_anomaly(tmp_path):
    router = FakeRouter(model_write={"write_kind": "anomaly", "category": "EQUIPMENT",
                                    "severity": 2})
    app, runtime, svc = _auto_graph(tmp_path, router)
    c = {"configurable": {"thread_id": "W9"}}
    app.invoke(_state("设备冒烟了，登记一下"), c)
    assert app.get_state(c).next == ("human_confirm",)   # NEVER bypass confirmation
    iv = _iv(app, c)
    assert iv["kind"] == "HUMAN_CONFIRM_REQUIRED" and iv["write_kind"] == "anomaly"
    assert runtime.repo.count_difficulties() == 0 and svc.count_reports() == 0
    r2 = app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    assert r2["node_exec_info"]["readback_found"] is True
    assert svc.count_reports() == 1 and svc.count_audits() == 1
    assert runtime.repo.count_difficulties() == 0 and runtime.repo.count_audits() == 0


def test_W10_auto_difficulty_writes_only_difficulty(tmp_path):
    router = FakeRouter(model_write={"write_kind": "difficulty"})
    app, runtime, svc = _auto_graph(tmp_path, router)
    c = {"configurable": {"thread_id": "W10"}}
    app.invoke(_state("第二步还不会，帮我记录"), c)
    r2 = app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    assert runtime.repo.count_difficulties() == 1 and runtime.repo.count_audits() == 1
    assert svc.count_reports() == 0 and svc.count_audits() == 0
    assert r2["node_exec_info"]["write_output"]["status"] == "student_reported"


def test_W11_auto_cancel_writes_nothing(tmp_path):
    router = FakeRouter(model_write={"write_kind": "anomaly", "category": "SAFETY",
                                    "severity": 2})
    app, runtime, svc = _auto_graph(tmp_path, router)
    c = {"configurable": {"thread_id": "W11"}}
    app.invoke(_state("设备报警了，记一下"), c)
    r2 = app.invoke(Command(resume={"confirm_action": "CANCEL"}), c)
    assert r2["node_exec_info"]["no_write"] is True
    assert runtime.repo.count_difficulties() == 0 and svc.count_reports() == 0
    assert app.get_state(c).next == ()


def test_W12_auto_degraded_model_falls_back_to_difficulty(tmp_path):
    # ROUND-6 BASELINE REVISION: the old input was "设备冒烟了" (a hard safety
    # event), which MUST now be escalated, not demoted. This test keeps its
    # original meaning with a NON-safety learning sentence; the original
    # safety-text case moved to test_write_12b below and to
    # tests/unit/test_safety_escalation.py (T-SAFE-2).
    router = FakeRouter(model_write={"write_kind": "anomaly"}, degraded=True)
    app, runtime, svc = _auto_graph(tmp_path, router)
    c = {"configurable": {"thread_id": "W12"}}
    app.invoke(_state("第三步的工件坐标系我还没理解，帮我记录"), c)
    r2 = app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    assert runtime.repo.count_difficulties() == 1     # conservative verified path
    assert svc.count_reports() == 0


def test_W12b_auto_degraded_model_on_safety_text_escalates(tmp_path):
    # The exact behaviour the Round-5 baseline got WRONG: degraded model +
    # smoking device used to write a difficulty record and no anomaly at all.
    router = FakeRouter(model_write={"write_kind": "anomaly"}, degraded=True)
    app, runtime, svc = _auto_graph(tmp_path, router)
    c = {"configurable": {"thread_id": "W12b"}}
    r1 = app.invoke(_state("设备冒烟了"), c)
    assert r1["node_exec_info"]["write_kind"] == "anomaly"
    assert app.get_state(c).next == ("human_confirm",)
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0
    app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    assert svc.count_reports() == 1 and runtime.repo.count_difficulties() == 0
