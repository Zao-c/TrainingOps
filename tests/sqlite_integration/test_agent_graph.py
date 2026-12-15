"""Real LOCAL SUBSTITUTE tests for the LangGraph closed loop.

Uses MemorySaver (in-process) except test_T_A7, which uses a real two-process
SqliteSaver recovery. NOT a real model E2E (HALT-4 still open).
"""
import json
import os
import subprocess
import sys
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import pytest
from langgraph.types import Command

from src.contracts import TrustedContext, JsonlTraceSink, ConfirmAction, Intent
from src.persistence import make_engine, make_session_factory, init_db, seed_synthetic_p01, TrainingRepository
from src.persistence.seed import SYN
from src.tools.runtime import ToolRuntime
from src.agent.graph import build_graph
from src.agent.checkpointer import memory_checkpointer
from src.agent.nodes import DeterministicRouter


@pytest.fixture()
def env(tmp_path):
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    ctx = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                      [SYN["class_1"]], "TRC-G", "REQ-G")
    sink = JsonlTraceSink(str(tmp_path / "trace.jsonl"))
    runtime = ToolRuntime(ctx=ctx, repo=TrainingRepository(sf), trace=sink)
    return runtime, tmp_path, memory_checkpointer()


def initial(message, **over):
    st = {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
          "task_version_id": SYN["task_version"], "evidence_refs": [],
          "pending_proposal": None, "error_code": None,
          "node_exec_info": {"user_message": message}}
    st.update(over)
    return st


def cfg(tid="T1"):
    return {"configurable": {"thread_id": tid}}


# ---- S2: ask today's task ----
def test_S2_ask_today_task(env):
    runtime, tmp, cp = env
    app = build_graph(runtime, checkpointer=cp)
    out = app.invoke(initial("今天要做什么"), cfg())
    info = out["node_exec_info"]
    assert out["intent"] == Intent.ASK_TODAY_TASK.value
    assert SYN["task_version"] in info["answer"]
    assert "3 步" in info["answer"]
    assert "get_lesson_task" in (tmp / "trace.jsonl").read_text(encoding="utf-8")


# ---- S3: knowledge with verified citations ----
def test_S3_knowledge_uses_current_version_evidence(env):
    runtime, tmp, cp = env
    app = build_graph(runtime, checkpointer=cp)
    out = app.invoke(initial("第二步如何理解"), cfg("T2"))
    info = out["node_exec_info"]
    assert out["intent"] == Intent.ASK_STEP_KNOWLEDGE.value
    assert info.get("verified_evidence_ids")
    assert all(x.startswith("EV-SYN-") and x != "EV-SYN-WRONG"
               for x in info["verified_evidence_ids"])
    assert "虚构" not in info["answer"]


# ---- S3 negative: wrong task version yields no fabricated source (F08) ----
def test_S3_wrong_version_no_fabrication(env):
    runtime, tmp, cp = env
    app = build_graph(runtime, checkpointer=cp)
    out = app.invoke(initial("如何理解", task_version_id="TV-SYN-OTHER-CLASS"), cfg("T2b"))
    info = out["node_exec_info"]
    assert out["error_code"] in ("FAIL_LLM_ROUTE", "FAIL_AUTHZ", "FAIL_NOT_FOUND")
    assert out["evidence_refs"] == []
    assert "无依据" in info["answer"] or "虚构" in info["answer"] or "未完成" in info["answer"]


# ---- S4/S5: propose pauses BEFORE any write; CANCEL writes nothing (F01) ----
@pytest.mark.parametrize("decision", [
    {"confirm_action": "CANCEL"}, "CANCEL", {"confirm_action": "invalid"}, {"comment": "cancel"},
], ids=["dict", "string", "invalid", "missing"])
def test_S4_cancel_writes_nothing(env, decision):
    runtime, tmp, cp = env
    app = build_graph(runtime, checkpointer=cp)
    c = cfg("T3")
    r1 = app.invoke(initial("第二步还不会，帮我记录"), c)
    st = app.get_state(c)
    assert st.next == ("human_confirm",)
    assert runtime.repo.count_difficulties() == 0
    iv = None
    for t in st.tasks:
        for i in getattr(t, "interrupts", ()) or ():
            iv = i.value
    assert iv is not None and iv["kind"] == "HUMAN_CONFIRM_REQUIRED"
    assert iv["choices"] == ["CONFIRM", "MODIFY", "CANCEL"]
    assert iv["operation_id"].startswith("OP-SYN-")
    r2 = app.invoke(Command(resume=decision), c)
    assert r2["node_exec_info"]["confirm_action"] == "CANCEL"
    assert r2["node_exec_info"]["no_write"] is True
    assert runtime.repo.count_difficulties() == 0 and runtime.repo.count_audits() == 0
    assert app.get_state(c).next == ()


# ---- S5: CONFIRM writes exactly one row + audit, readback found (P01-E2E-01) ----
def test_S5_confirm_writes_once(env):
    runtime, tmp, cp = env
    app = build_graph(runtime, checkpointer=cp)
    c = cfg("T4")
    r1 = app.invoke(initial("第二步还不会，帮我记录"), c)
    op = (app.get_state(c).values.get("pending_proposal") or {}).get("operation_id")
    assert op and op.startswith("OP-SYN-")
    r2 = app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    info = r2["node_exec_info"]
    assert info["write_output"]["created"] is True
    assert info["write_output"]["status"] == "student_reported"  # F09
    assert info["readback_found"] is True
    assert runtime.repo.count_difficulties() == 1 and runtime.repo.count_audits() == 1
    assert "record_id" in info["answer"]
    assert app.get_state(c).next == ()


# ---- F04: repeated CONFIRM with same operation_id is idempotent ----
def test_F04_duplicate_confirm_is_idempotent(env):
    runtime, tmp, cp = env
    app = build_graph(runtime, checkpointer=cp)
    c = cfg("T5")
    app.invoke(initial("帮我记录困难"), c)
    p = dict(app.get_state(c).values["pending_proposal"])
    r2 = app.invoke(Command(resume={"confirm_action": "CONFIRM"}), c)
    rid = r2["node_exec_info"]["write_output"]["record_id"]
    # A second, independent write call with the same server-held proposal.
    from src.contracts import Proposal
    from src.tools import save_difficulty_record
    again = save_difficulty_record(runtime, {
        "proposal_id": p["proposal_id"], "operation_id": p["operation_id"],
        "proposal_version": p["proposal_version"], "confirm_action": "CONFIRM"},
        proposal=Proposal(**p))
    assert again["created"] is False and again["record_id"] == rid
    assert runtime.repo.count_difficulties() == 1 and runtime.repo.count_audits() == 1


# ---- F08: forced UNKNOWN routing never writes ----
def test_F08_unknown_route_no_write(env):
    runtime, tmp, cp = env
    app = build_graph(runtime, checkpointer=cp, router=DeterministicRouter(forced="UNKNOWN"))
    out = app.invoke(initial("帮我记录困难"), cfg("T6"))
    assert out["intent"] == "UNKNOWN"
    assert "未调用任何写入" in out["node_exec_info"]["answer"]
    assert runtime.repo.count_difficulties() == 0


# ---- F07: REAL two-process restart with persistent SqliteSaver ----
def test_F07_two_process_checkpoint_recovery(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    script = os.path.join(root, "scripts", "agent_turn.py")
    biz = str(tmp_path / "biz.db")
    ckpt = str(tmp_path / "ckpt.db")
    tr = str(tmp_path / "trace1.jsonl")
    args1 = [sys.executable, script, "--mode", "start", "--biz-db", biz,
             "--ckpt-db", ckpt, "--thread-id", "THREAD-RESTART",
             "--message", "第二步还不会，帮我记录", "--trace-path", tr]
    p1 = subprocess.run(args1, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert p1.returncode == 0, (p1.stdout or "") + (p1.stderr or "")
    r1 = json.loads(p1.stdout.strip().splitlines()[-1])
    assert r1["next"] == ["human_confirm"]
    assert r1["difficulty_count"] == 0 and r1["audit_count"] == 0
    op1 = r1["operation_id"]
    assert op1 and op1.startswith("OP-SYN-")
    assert r1["interrupt_value"]["operation_id"] == op1

    tr2 = str(tmp_path / "trace2.jsonl")
    args2 = [sys.executable, script, "--mode", "resume", "--biz-db", biz,
             "--ckpt-db", ckpt, "--thread-id", "THREAD-RESTART",
             "--confirm-action", "CONFIRM", "--trace-path", tr2]
    p2 = subprocess.run(args2, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert p2.returncode == 0, (p2.stdout or "") + (p2.stderr or "")
    r2 = json.loads(p2.stdout.strip().splitlines()[-1])
    assert r2["operation_id"] == op1          # NOT regenerated (prepare node not re-run)
    assert r2["confirm_action"] == "CONFIRM"
    assert r2["created"] is True and r2["readback_found"] is True
    assert r2["difficulty_count"] == 1 and r2["audit_count"] == 1
    assert r2["next"] == []
    # Trace files must not leak plaintext user_id / credentials.
    for t in (tr, tr2):
        text = open(t, encoding="utf-8").read()
        assert SYN["student_a"] not in text
        assert "user_hash" in text


@pytest.mark.parametrize("stale_action", [None, "CONFIRM"])
def test_failed_proposal_finishes_without_confirmation(env, monkeypatch, stale_action):
    from src.agent import nodes
    from src.contracts import ContractError, FailCode

    runtime, _, cp = env
    real_dispatch = nodes.dispatch

    def dispatch(rt, tool_name, payload, **kwargs):
        if tool_name == "propose_difficulty_record":
            raise ContractError(FailCode.FAIL_DB, "proposal service unavailable")
        return real_dispatch(rt, tool_name, payload, **kwargs)

    monkeypatch.setattr(nodes, "dispatch", dispatch)
    app = build_graph(runtime, checkpointer=cp)
    c = cfg("T-PREP-FAIL")
    state = initial("帮我记录困难")
    if stale_action:
        state["node_exec_info"]["confirm_action"] = stale_action
    out = app.invoke(state, c)
    assert out["error_code"] == "FAIL_DB"
    assert "proposal service unavailable" in out["node_exec_info"]["answer"]
    assert app.get_state(c).next == ()
    assert out.get("pending_proposal") is None
    assert runtime.repo.count_difficulties() == 0
    assert runtime.repo.count_audits() == 0


@pytest.mark.parametrize("action", ["CONFIRM", "MODIFY", "CANCEL"])
def test_confirmation_failure_takes_priority_over_previous_action(action):
    from src.agent.graph import route_after_confirm

    state = initial("帮我记录困难", error_code="FAIL_AUTHZ",
                    node_exec_info={"confirm_action": action})
    assert route_after_confirm(state) == "degrade"
