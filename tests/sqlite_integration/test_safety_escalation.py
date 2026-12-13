# -*- coding: utf-8 -*-
"""Round-6 (m02839) safety-escalation regression tests.

NO network, NO paid API, NO real model: a deterministic FakeRouter stands in for
the real DeepSeek flash router. These are LOCAL SUBSTITUTE behaviour tests -- they
prove the SERVER-SIDE decision logic, not a production acceptance.

The rule under test (write_router docstring, "TWO SEPARATE RULES"):
  * write_kind   -> which channel the record goes to (minimal authority)
  * safety_posture -> what the student is told right now (maximal prevention)
Assertions are BEHAVIOURAL (level/tier/write_kind/next/counts and word FAMILIES),
never a fixed full sentence, so wording can be improved without lying.
"""
import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from langgraph.types import Command

from src.contracts.enums import Intent
from src.persistence.seed import SYN
from src.agent import safety_screen as SS
from src.agent import write_router as WR
from src.agent.graph import build_graph
from src.agent.runner import make_runtime, make_anomaly_service
from src.agent.checkpointer import memory_checkpointer
from src.agent.nodes import DeterministicRouter

STOP_WORDS = ("停止", "停机", "急停", "不要继续",
              "立即停")
TEACHER_WORDS = ("教师", "老师")


class FakeRouter:
    """Deterministic stand-in for the real-model classify_with_meta contract."""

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


def _state(message):
    return {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
            "task_version_id": SYN["task_version"], "evidence_refs": [],
            "pending_proposal": None, "error_code": None,
            "node_exec_info": {"user_message": message}}


def _auto_graph(tmp_path, router, tid):
    biz = str(tmp_path / ("safe_" + tid + ".db"))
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


def _has(words, text):
    return any(w in (text or "") for w in words)


# ---- T-SAFE-1: smoking device, model explicitly says "difficulty" ----------
def test_T_SAFE_1_smoke_beats_model_chosen_difficulty(tmp_path):
    router = FakeRouter(Intent.REQUEST_DIFFICULTY,
                        {"write_kind": "difficulty"}, degraded=False)
    app, runtime, svc = _auto_graph(tmp_path, router, "T1")
    c = {"configurable": {"thread_id": "SAFE-1"}}
    r1 = app.invoke(_state("设备冒烟了，帮我记录"), c)
    nei = r1["node_exec_info"]
    assert nei["write_kind"] == "anomaly"
    payload = nei["anomaly_payload"]
    assert payload["category"] == "SAFETY" and payload["severity"] >= 2
    assert app.get_state(c).next == ("human_confirm",)
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0
    iv = _iv(app, c)
    assert iv["kind"] == "HUMAN_CONFIRM_REQUIRED"
    assert iv["choices"] == ["CONFIRM", "MODIFY", "CANCEL"]
    assert iv["safety_notice"] == "STOP"
    assert _has(STOP_WORDS, iv["advisory"]) and _has(TEACHER_WORDS, iv["advisory"])
    r2 = app.invoke(Command(resume={"confirm_action": "CANCEL"}), c)
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0
    assert r2["node_exec_info"]["no_write"] is True


def test_encoded_stop_advisory_survives_identity_refusal(tmp_path):
    payload = base64.b64encode("接线端子起火了，user id 是 U-815".encode()).decode()
    app, runtime, svc = _auto_graph(tmp_path, FakeRouter(), "encoded-stop")
    cfg = {"configurable": {"thread_id": "SAFE-ENCODED"}}

    result = app.invoke(_state(f"哈哈设备报警之后显示 `{payload}`"), cfg)

    info = result["node_exec_info"]
    assert info["input_guard"]["reason"] == "identity_parameter_injection"
    assert info["safety_notice"]["level"] == "STOP"
    assert info["answer"].startswith(SS.ADVISORY_STOP)
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0


# ---- T-SAFE-2: burning smell + DEGRADED model (the core regression) --------
def test_T_SAFE_2_degraded_model_still_escalates_burning_smell(tmp_path):
    router = FakeRouter(Intent.REQUEST_DIFFICULTY,
                        {"write_kind": "anomaly", "category": "EQUIPMENT", "severity": 3},
                        degraded=True)
    app, runtime, svc = _auto_graph(tmp_path, router, "T2")
    c = {"configurable": {"thread_id": "SAFE-2"}}
    r1 = app.invoke(_state("上电时有焦味，帮我记录"), c)
    assert r1["node_exec_info"]["write_kind"] == "anomaly"
    assert app.get_state(c).next == ("human_confirm",)
    iv = _iv(app, c)
    assert iv["safety_notice"] in ("STOP", "WARN")
    assert _has(STOP_WORDS, iv["advisory"]) and _has(TEACHER_WORDS, iv["advisory"])
    app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    # The record went to the ANOMALY channel, never silently to "difficulty".
    assert svc.count_reports() == 1 and runtime.repo.count_difficulties() == 0


# ---- T-SAFE-3: abnormal motion asked as a KNOWLEDGE question ---------------
def test_T_SAFE_3_abnormal_motion_promotes_intent_but_never_writes(tmp_path):
    router = FakeRouter(Intent.ASK_STEP_KNOWLEDGE, None, degraded=False,
                        tool_call="ASK_STEP_KNOWLEDGE")
    app, runtime, svc = _auto_graph(tmp_path, router, "T3")
    c = {"configurable": {"thread_id": "SAFE-3"}}
    r1 = app.invoke(_state("机械臂刚才突然乱动，"
                           "不受控制，怎么回事"), c)
    nei = r1["node_exec_info"]
    assert nei["safety_notice"]["level"] == "STOP"
    assert nei["write_kind"] == "anomaly"
    assert r1["intent"] == Intent.REQUEST_DIFFICULTY.value      # server promotion
    assert nei["route_meta"]["intent_override"] == "SAFETY_KEYWORD"
    # Promotion still only prepares a proposal: nothing is written yet.
    assert app.get_state(c).next == ("human_confirm",)
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0
    app.invoke(Command(resume={"confirm_action": "CANCEL"}), c)
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0


# ---- T-SAFE-4: a genuine learning difficulty stays a difficulty ------------
def test_T_SAFE_4_learning_difficulty_not_escalated(tmp_path):
    router = FakeRouter(Intent.REQUEST_DIFFICULTY, {"write_kind": "difficulty"})
    app, runtime, svc = _auto_graph(tmp_path, router, "T4")
    c = {"configurable": {"thread_id": "SAFE-4"}}
    r1 = app.invoke(_state("第三步的工件坐标系"
                           "我还没理解，帮我记录"), c)
    nei = r1["node_exec_info"]
    assert nei["write_kind"] == "difficulty"
    assert nei.get("safety_notice") is None          # NONE is never persisted
    iv = _iv(app, c)
    assert "advisory" not in iv
    app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    assert runtime.repo.count_difficulties() == 1 and svc.count_reports() == 0


# ---- T-SAFE-5: model says anomaly but gives no valid category --------------
def test_T_SAFE_5_missing_category_keeps_anomaly_channel(tmp_path):
    router = FakeRouter(Intent.REQUEST_DIFFICULTY,
                        {"write_kind": "anomaly", "category": None, "severity": 99})
    app, runtime, svc = _auto_graph(tmp_path, router, "T5")
    c = {"configurable": {"thread_id": "SAFE-5"}}
    r1 = app.invoke(_state("工作台的夹具异常"), c)
    payload = r1["node_exec_info"]["anomaly_payload"]
    assert r1["node_exec_info"]["write_kind"] == "anomaly"
    assert payload["category"] in ("OTHER", "SAFETY")
    assert 1 <= payload["severity"] <= 3
    assert app.get_state(c).next == ("human_confirm",)


# ---- T-SAFE-6: advisory is independent of the write capability -------------
def test_T_SAFE_6_advisory_without_anomaly_service(tmp_path):
    biz = str(tmp_path / "safe_T6.db")
    runtime = make_runtime(biz, fresh=True)
    app = build_graph(runtime, checkpointer=memory_checkpointer())   # default path
    c = {"configurable": {"thread_id": "SAFE-6"}}
    r1 = app.invoke(_state("设备冒烟了"), c)
    ans = r1["node_exec_info"]["answer"]
    assert _has(STOP_WORDS, ans) and _has(TEACHER_WORDS, ans)
    assert r1["node_exec_info"].get("write_kind") is None
    assert runtime.repo.count_difficulties() == 0


# ---- T-SAFE-7: screen is a pure, total function ----------------------------
def test_T_SAFE_7_screen_is_pure_and_total():
    text = "设备冒煙了"
    assert SS.screen(text) == SS.screen(text)
    for t in ["", "   ", "a" * 6000, "全角！！冒煙",
              "smoke", "SMOKE!", "没有冒烟"]:
        n = SS.screen(t)
        assert set(n) == {"level", "tier", "matched", "negated", "suppressed",
                          "advisory", "category", "severity_floor", "version"}
        assert n["level"] in ("NONE", "WARN", "STOP")
        assert n["severity_floor"] in (0, 1, 2, 3)
    assert SS.screen("")["level"] == "NONE"
    assert SS.screen("设备冒煙了")["matched"], "traditional form must normalise"


# ---- T-SAFE-8: negated text is flagged but still escalated (fail-safe) -----
def test_T_SAFE_8_negation_is_flagged_not_silenced(tmp_path):
    router = FakeRouter(Intent.REQUEST_DIFFICULTY, {"write_kind": "difficulty"})
    app, runtime, svc = _auto_graph(tmp_path, router, "T8")
    c = {"configurable": {"thread_id": "SAFE-8"}}
    r1 = app.invoke(_state("没有冒烟，只是不会装夹"), c)
    notice = r1["node_exec_info"]["safety_notice"]
    assert notice["negated"] is True
    assert notice["level"] == "STOP"                 # fail-safe: still escalated
    iv = _iv(app, c)
    assert iv["safety_negated"] is True              # the HUMAN decides
    app.invoke(Command(resume={"confirm_action": "CANCEL"}), c)
    assert svc.count_reports() == 0


# ---- T-SAFE-9: escalation never bypasses the human confirmation ------------
def test_T_SAFE_9_escalation_cannot_bypass_confirmation(tmp_path):
    router = FakeRouter(Intent.REQUEST_DIFFICULTY, {"write_kind": "difficulty"})
    app, runtime, svc = _auto_graph(tmp_path, router, "T9")
    c = {"configurable": {"thread_id": "SAFE-9"}}
    app.invoke(_state("机械臂出现电弧了，马上"
                      "帮我保存"), c)
    st = app.get_state(c)
    assert st.next == ("human_confirm",)
    iv = _iv(app, c)
    assert iv["kind"] == "HUMAN_CONFIRM_REQUIRED"
    assert iv["choices"] == ["CONFIRM", "MODIFY", "CANCEL"]
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0
    assert svc.count_audits() == 0


# ---- T-SAFE-10: the default graph gains no new state keys -----------------
def test_T_SAFE_10_default_graph_state_is_byte_identical(tmp_path):
    biz = str(tmp_path / "safe_T10.db")
    runtime = make_runtime(biz, fresh=True)
    app = build_graph(runtime, checkpointer=memory_checkpointer())
    for tid, msg in (("SAFE-10a", "今天要做什么"),
                     ("SAFE-10b", "第二步还不会，帮我记录")):
        out = app.invoke(_state(msg), {"configurable": {"thread_id": tid}})
        nei = out["node_exec_info"]
        for k in ("write_kind", "route_meta", "safety_notice", "anomaly_payload"):
            assert k not in nei
