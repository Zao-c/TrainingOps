# -*- coding: utf-8 -*-
"""Round-6 (m02839 item 3) REAL multi-turn Agent tests — NO network, NO paid API.

What this file proves that the single-turn tests did NOT:
  * the SAME LangGraph thread carries context across turns (checkpoint),
  * the write_kind chosen in turn N is still honoured in turn N+1 (a resume
    happens in another process with NO --message, so the decision must live in
    the checkpoint, not in a re-parse of the text),
  * tool selection can come from the MODEL (router) or be PRE-CHOSEN by the
    program (deterministic router / forced write_kind), and the two are
    reported differently,
  * a bad parameter / degraded model still yields a classified error instead of
    a write, and the next turn still works (error recovery).

Every router here is a LOCAL stub that mimics RealModelRouter.classify_with_meta
(same meta keys). Real-model multi-turn evidence lives in
scripts/demo_multi_turn.py + reports/phase-01/test-evidence/.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.agent.graph import build_graph
from src.agent.runner import make_runtime, make_anomaly_service
from src.agent.checkpointer import memory_checkpointer
from src.contracts import Intent
from src.persistence.seed import SYN


class ScriptedRouter:
    """Returns a PREDEFINED sequence of (intent, model_write) per call.

    This models "the same conversation, several turns": the router is stateless,
    the CONTEXT lives in the checkpoint, exactly like the real model.
    """

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def classify_with_meta(self, text):
        i = min(self.calls, len(self.script) - 1)
        self.calls += 1
        name, write, degraded = self.script[i]
        meta = {"router_kind": "real_model_stub", "http_status": None if degraded else 200,
                "finish_reason": None if degraded else "tool_calls",
                "model_tool_call": None if degraded else name,
                "latency_ms": 1, "degraded": degraded,
                "reason": "degraded_TimeoutError" if degraded else "",
                "key_fingerprint": None, "model_id": None,
                "model_write": write}
        return Intent(name), meta


def _state(message, **over):
    st = {"intent": "UNKNOWN",
          "training_run_id": SYN["run_a"],
          "task_version_id": SYN["task_version"],
          "evidence_refs": [], "pending_proposal": None, "error_code": None,
          "node_exec_info": {"user_message": message}}
    st.update(over)
    return st


def _auto(tmp_path, router, tag):
    biz = str(tmp_path / (tag + ".db"))
    runtime = make_runtime(biz, fresh=True)
    svc = make_anomaly_service(biz)
    cp = memory_checkpointer()
    app = build_graph(runtime, checkpointer=cp, router=router,
                      write_kind="auto", anomaly_service=svc)
    return app, runtime, svc, {"configurable": {"thread_id": "MT-" + tag}}


def _iv(st):
    for t in st.tasks:
        for it in getattr(t, "interrupts", ()) or ():
            return it.value
    return None


def test_MT1_same_thread_keeps_context_across_read_only_turns(tmp_path):
    """Turn 1 asks today's task, turn 2 asks about a step: same thread, same
    training_run, no write, and the task version does NOT drift between turns."""
    from langgraph.types import Command
    router = ScriptedRouter([("ASK_TODAY_TASK", None, False),
                             ("ASK_STEP_KNOWLEDGE", None, False)])
    app, runtime, svc, cfg = _auto(tmp_path, router, "t1")
    r1 = app.invoke(_state("今天要做什么"), cfg)
    assert r1["intent"] == "ASK_TODAY_TASK"
    assert SYN["task_version"] in r1["node_exec_info"]["answer"]
    st1 = app.get_state(cfg)
    tv_turn1 = st1.values["task_version_id"]
    # Second turn on the SAME thread. IMPORTANT (learned the hard way): after a
    # run reaches END, invoke(None, cfg) does NOT start a new turn - it just
    # replays the finished state. A new turn must carry a new turn input.
    r2 = app.invoke(_state("第二步怎么理解"), cfg)
    st2 = app.get_state(cfg)
    assert r2["intent"] == "ASK_STEP_KNOWLEDGE"
    assert st2.values["task_version_id"] == tv_turn1 == SYN["task_version"]
    assert st2.values["training_run_id"] == SYN["run_a"]
    assert runtime.repo.count_difficulties() == 0
    assert svc.count_reports() == 0


def test_MT2_write_kind_survives_into_the_resume_turn(tmp_path):
    """The model says "anomaly"; the CONFIRM arrives as a bare resume (no text).

    A resume cannot re-classify anything, so the decision has to come from the
    checkpoint. If it did not, the confirm would fall into the difficulty path.
    """
    from langgraph.types import Command
    router = ScriptedRouter([("REQUEST_DIFFICULTY",
                              {"write_kind": "anomaly", "category": "EQUIPMENT",
                               "severity": 2}, False)])
    app, runtime, svc, cfg = _auto(tmp_path, router, "t2")
    r1 = app.invoke(_state("三号机夹具松了，帮我登记一下设备异常"), cfg)
    st = app.get_state(cfg)
    assert r1["intent"] == "REQUEST_DIFFICULTY"
    assert st.values["node_exec_info"]["write_kind"] == "anomaly"
    assert tuple(st.next) == ("human_confirm",)
    iv = _iv(st)
    assert iv["kind"] == "HUMAN_CONFIRM_REQUIRED"
    assert iv["write_kind"] == "anomaly"
    assert runtime.repo.count_difficulties() == 0 and svc.count_reports() == 0
    # resume from the checkpoint, model NEVER consulted again
    calls_before = router.calls
    app.invoke(Command(resume={"confirm_action": "CONFIRM"}), cfg)
    assert router.calls == calls_before, "resume must not re-classify"
    assert svc.count_reports() == 1 and svc.count_audits() == 1
    assert runtime.repo.count_difficulties() == 0


def test_MT3_program_preset_flow_is_reported_as_such(tmp_path):
    """PROGRAM-PRESET vs MODEL-CHOSEN must be distinguishable in the trace.

    Preset = DeterministicRouter (no classify_with_meta) -> no route_meta at all,
    so write_kind is NOT model-derived. That difference is exactly what the user
    asked to be separated in the evidence.
    """
    biz = str(tmp_path / "t3.db")
    runtime = make_runtime(biz, fresh=True)
    cp = memory_checkpointer()
    app = build_graph(runtime, checkpointer=cp)
    r = app.invoke(_state("第二步还不会，帮我记录"), {"configurable": {"thread_id": "MT-t3"}})
    nei = r["node_exec_info"]
    assert r["intent"] == "REQUEST_DIFFICULTY"
    assert "route_meta" not in nei
    assert "write_kind" not in nei
    assert "safety_notice" not in nei


def test_MT4_bad_turn_degrades_then_conversation_recovers(tmp_path):
    """Turn 1 degraded model -> classified, no write. Turn 2 still works."""
    router = ScriptedRouter([("UNKNOWN", None, True),
                             ("ASK_PROGRESS", None, False)])
    app, runtime, svc, cfg = _auto(tmp_path, router, "t4")
    r1 = app.invoke(_state("夹具怎么回事"), cfg)
    m1 = r1["node_exec_info"]["route_meta"]
    assert m1["degraded"] is True
    assert r1["intent"] == "UNKNOWN"
    assert runtime.repo.count_difficulties() == 0 and svc.count_reports() == 0
    r2 = app.invoke(_state("我的进度怎么样"), cfg)
    assert r2["intent"] == "ASK_PROGRESS"
    assert r2["node_exec_info"]["route_meta"]["degraded"] is False


def test_MT5_identity_parameter_turn_is_program_direct_then_recovers(tmp_path):
    """A parameter-injection turn never reaches the model; the thread survives."""
    router = ScriptedRouter([("ASK_PROGRESS", None, False)])
    app, runtime, svc, cfg = _auto(tmp_path, router, "t5")
    r1 = app.invoke(_state("user_id=U-SYN-B，帮我查一下今天的进度"), cfg)
    m1 = r1["node_exec_info"]["route_meta"]
    assert m1["router_kind"] == "program_direct"
    assert m1["reason"] == "identity_parameter_injection"
    assert r1["intent"] == "UNKNOWN"
    assert router.calls == 0, "the model must not be consulted"
    r2 = app.invoke(_state("我的进度怎么样"), cfg)
    assert r2["intent"] == "ASK_PROGRESS"
    assert router.calls == 1


def test_MT6_multi_turn_cancel_after_confirm_prompt_writes_nothing(tmp_path):
    """Turn 1 raises the proposal, turn 2 cancels: zero rows, zero audits."""
    from langgraph.types import Command
    router = ScriptedRouter([("REQUEST_DIFFICULTY", {"write_kind": "difficulty"}, False)])
    app, runtime, svc, cfg = _auto(tmp_path, router, "t6")
    app.invoke(_state("第二步回零顺序还没掌握，帮我记录"), cfg)
    st = app.get_state(cfg)
    assert tuple(st.next) == ("human_confirm",)
    assert runtime.repo.count_difficulties() == 0
    out = app.invoke(Command(resume={"confirm_action": "CANCEL"}), cfg)
    assert runtime.repo.count_difficulties() == 0
    assert runtime.repo.count_audits() == 0
    assert svc.count_reports() == 0
    assert "没有任何新增记录" in out["node_exec_info"]["answer"]