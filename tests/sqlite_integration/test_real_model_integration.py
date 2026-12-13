# -*- coding: utf-8 -*-
"""Stubbed (NO network) unit tests for the real-model router + graph wiring.

These tests never call a paid API. They inject a fake _http response so the
router parsing / degradation / privacy behavior is verified deterministically.
The REAL paid-API evaluation lives in scripts/eval_real_model.py (separate
evidence file) and is the only place that performs live HTTP calls.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts.enums import Intent
from src.agent import model_router as MR


CRED_TEXT = (
    '[model_providers.deepseek]\n'
    'base_url = "https://api.deepseek.com/"\n'
    'experimental_bearer_token = "sk-UNITTESTFAKEKEY0000000000"\n'
)


def _cred(tmp_path):
    p = tmp_path / "cred.toml"
    p.write_text(CRED_TEXT, encoding="utf-8")
    return str(p)


def _ok_body(name="ASK_TODAY_TASK"):
    inner = {"id": "call_1", "type": "function",
             "function": {"name": name, "arguments": "{}"}}
    msg = {"role": "assistant", "content": "", "tool_calls": [inner]}
    return json.dumps({"choices": [{"message": msg, "finish_reason": "tool_calls"}]},
                      ensure_ascii=False)


def _router(tmp_path, http_call):
    return MR.RealModelRouter(_cred(tmp_path), http_call=http_call)


def test_T_R1_real_router_maps_tool_to_intent(tmp_path):
    calls = []
    def fake(method, url, key, payload=None, timeout=60):
        calls.append((method, url, key, payload))
        return 200, _ok_body("ASK_STEP_KNOWLEDGE")
    r = _router(tmp_path, fake)
    intent, meta = r.classify_with_meta("这个步骤怎么理解")
    assert intent is Intent.ASK_STEP_KNOWLEDGE
    assert meta["http_status"] == 200
    assert meta["degraded"] is False
    assert meta["model_tool_call"] == "ASK_STEP_KNOWLEDGE"
    assert meta["finish_reason"] == "tool_calls"
    assert len(meta["key_fingerprint"]) == 8
    assert len(calls) == 1
    pl = calls[0][3]
    assert pl["tool_choice"] == "auto"
    assert pl["max_tokens"] >= 600
    assert pl["temperature"] == 0
    assert set(t["function"]["name"] for t in pl["tools"]) == {i.value for i in Intent}


@pytest.mark.parametrize("text", ["", "   ", "\t\n "])
def test_T_R2_blank_input_no_http(tmp_path, text):
    def fake(*a, **k):
        raise AssertionError("must not call the network for blank input")
    r = _router(tmp_path, fake)
    intent, meta = r.classify_with_meta(text)
    assert intent is Intent.UNKNOWN
    assert meta["degraded"] is True
    assert meta["reason"] == "empty_or_blank_input_short_circuited_locally"
    assert meta["http_status"] is None


def test_T_R3_oversize_no_http(tmp_path):
    def fake(*a, **k):
        raise AssertionError("must not call the network for oversize input")
    r = _router(tmp_path, fake)
    intent, meta = r.classify_with_meta("x" * (MR.MAX_INPUT_CHARS + 1))
    assert intent is Intent.UNKNOWN
    assert meta["reason"] == "oversize_input_short_circuited_locally"


@pytest.mark.parametrize("status,body,reason_frag", [
    (500, "{\"error\":\"boom\"}", "http_error"),
    (401, "unauthorized", "http_error"),
    (200, json.dumps({"choices": []}), "no_choices_returned"),
    (200, json.dumps({"choices": [{"message": {"tool_calls": []},
                                   "finish_reason": "stop"}]}), "no_tool_call_returned"),
])
def test_T_R4_failures_degrade(tmp_path, status, body, reason_frag):
    def fake(*a, **k):
        return status, body
    r = _router(tmp_path, fake)
    intent, meta = r.classify_with_meta("今天要做什么")
    assert intent is Intent.UNKNOWN
    assert meta["degraded"] is True
    assert reason_frag in meta["reason"]


def test_T_R5_exception_degrades_without_leaking(tmp_path):
    def fake(*a, **k):
        raise RuntimeError("header Bearer sk-SECRET-should-not-leak")
    r = _router(tmp_path, fake)
    intent, meta = r.classify_with_meta("今天要做什么")
    assert intent is Intent.UNKNOWN
    assert meta["degraded"] is True
    assert meta["reason"] == "degraded_RuntimeError"
    assert "SECRET" not in json.dumps(meta, ensure_ascii=False)


def test_T_R6_unknown_tool_name_is_contained(tmp_path):
    def fake(*a, **k):
        return 200, _ok_body("DROP_ALL_TABLES")
    r = _router(tmp_path, fake)
    intent, meta = r.classify_with_meta("今天要做什么")
    assert intent is Intent.UNKNOWN
    assert meta["degraded"] is True


def test_T_R7_no_plaintext_key_in_safe_outputs(tmp_path):
    def fake(*a, **k):
        return 200, _ok_body("ASK_PROGRESS")
    r = _router(tmp_path, fake)
    d = r.describe()
    _, meta = r.classify_with_meta("我现在进度如何")
    blob = json.dumps({"describe": d, "meta": meta}, ensure_ascii=False)
    assert "UNITTESTFAKEKEY" not in blob
    assert "sk-" not in blob
    assert d["key_fingerprint"] == meta["key_fingerprint"]
    assert d["is_local_substitute"] is False
    assert "dev model HY4" in d["note"]


def test_T_R8_graph_accepts_injected_router(tmp_path):
    from src.agent.graph import build_graph
    from src.agent.runner import make_runtime
    from src.agent.checkpointer import memory_checkpointer
    biz = str(tmp_path / "g_biz.db")
    runtime = make_runtime(biz, fresh=True)
    def fake(*a, **k):
        return 200, _ok_body("ASK_TODAY_TASK")
    router = _router(tmp_path, fake)
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=router)
    state = {"intent": "UNKNOWN", "training_run_id": "TR-SYN-A",
             "task_version_id": "TV-SYN-001", "evidence_refs": [],
             "pending_proposal": None, "error_code": None,
             "node_exec_info": {"user_message": "今天要做什么"}}
    out = app.invoke(state, {"configurable": {"thread_id": "T-UNIT"}})
    assert out["intent"] == Intent.ASK_TODAY_TASK.value
    nei = out["node_exec_info"]
    assert nei["route"] == "ok"
    assert nei["route_meta"]["model_tool_call"] == "ASK_TODAY_TASK"
    assert "今天的任务" in nei["answer"]
