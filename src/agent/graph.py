"""Compile the Phase 01 LangGraph state graph (V1.1 §2.1 node diagram).

Integration-upgrade additions (all OPTIONAL, default OFF -> 120-test baseline intact):
  - rag_service: CourseRAGService -> real CH-SYN-* double-verification path.
  - write_kind="anomaly" + anomaly_service: swap 4 write nodes to the anomaly
    bounded context WITHOUT adding a new Intent enum value.
  - write_kind="auto" + anomaly_service: real model decides difficulty vs anomaly
    PER TURN from whitelisted arguments, dispatched inside the SAME 4 node names
    (Round-5, m02481). ZERO new nodes/enums/state fields.
  - router: inject RealModelRouter (real DeepSeek flash) via the same .classify().

Node NAMES, State shape and conditional-edge names are IDENTICAL in every mode,
so the two-process SqliteSaver checkpoint recovery (test_F07) keeps working.
"""
from __future__ import annotations
import warnings
from typing import Any, Dict

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

from langgraph.graph import StateGraph, END
from langgraph.types import Command

from src.contracts import ConfirmAction, Intent
from src.tools import route_confirm_action
from src.tools.runtime import ToolRuntime
from .state import AgentState, info
from . import nodes as N

__all__ = ["build_graph", "AgentState", "Command", "route_after_intent", "route_after_confirm"]


def route_after_intent(state: AgentState) -> str:
    return state.get("intent", Intent.UNKNOWN.value)


def route_after_prepare(state: AgentState) -> str:
    return "degrade" if state.get("error_code") else "confirm"


def route_after_confirm(state: AgentState) -> str:
    if state.get("error_code"):
        return "degrade"
    action = info(state, "confirm_action", ConfirmAction.CANCEL.value)
    return route_confirm_action(ConfirmAction(action), state.get("pending_proposal") or {})


def route_after_validate(state: AgentState) -> str:
    return "degrade" if state.get("error_code") else "read"


def build_graph(runtime: ToolRuntime, checkpointer=None, router=None,
                rag_service=None, write_kind: str = "difficulty", anomaly_service=None):
    """Build + compile.

    Defaults: DeterministicRouter (LOCAL SUBSTITUTE), EV-SYN-* business-repo
    citations, difficulty write path. Nothing changes unless explicitly injected.
    """
    if anomaly_service is not None and write_kind not in ("anomaly", "auto"):
        # Round-6 consistency guard: route_intent may decide "anomaly" from a
        # safety keyword, but with write_kind="difficulty" the anomaly payload
        # would be consumed by the DIFFICULTY nodes. Not unsafe (the human still
        # confirms), just inconsistent - say so instead of failing silently.
        warnings.warn(
            "build_graph: anomaly_service is wired but write_kind=%r, so a "
            "safety-escalated turn will be recorded as a difficulty. Use "
            "write_kind='auto' (or 'anomaly')." % (write_kind,),
            RuntimeWarning, stacklevel=2)
    router = router or N.DeterministicRouter()
    g = StateGraph(AgentState)
    g.add_node("load_training_context", N.make_load_training_context(runtime))
    g.add_node("route_intent", N.make_route_intent(router, anomaly_service))
    g.add_node("ask_today_task", N.make_ask_today_task(runtime))
    # Passing rag_service=None selects the byte-identical original EV-SYN-* path.
    g.add_node("ask_step_knowledge", N.make_ask_step_knowledge(runtime, rag_service))
    g.add_node("verify_citations", N.make_verify_citations(runtime, rag_service))
    g.add_node("ask_progress", N.make_ask_progress(runtime))

    if write_kind == "anomaly" and anomaly_service is not None:
        # Same 4 node names -> conditional edges + checkpoint recovery unchanged.
        from . import anomaly_nodes as AN
        g.add_node("prepare_difficulty_proposal", AN.make_anomaly_prepare(anomaly_service, runtime))
        g.add_node("human_confirm", AN.make_anomaly_human_confirm(runtime))
        g.add_node("validate_and_commit", AN.make_anomaly_validate_and_commit(anomaly_service, runtime))
        g.add_node("read_after_write", AN.make_anomaly_read_after_write(anomaly_service, runtime))
    elif write_kind == "auto" and anomaly_service is not None:
        # Round-5: dispatch PER TURN from node_exec_info["write_kind"], which the
        # real-model route_intent persisted into the checkpoint. The 4 node NAMES
        # stay identical, so conditional edges + two-process recovery are intact.
        from . import write_router as WR
        for _name in WR.WRITE_NODES:
            g.add_node(_name, WR.make_write_node(_name, runtime, anomaly_service))
    else:
        g.add_node("prepare_difficulty_proposal", N.make_prepare_difficulty_proposal(runtime))
        g.add_node("human_confirm", N.make_human_confirm(runtime))
        g.add_node("validate_and_commit", N.make_validate_and_commit(runtime))
        g.add_node("read_after_write", N.make_read_after_write(runtime))

    g.add_node("end_without_write", N.make_end_without_write(runtime))
    g.add_node("recompose", N.make_recompose(runtime))
    g.add_node("compose_result", N.make_compose_result())
    g.add_node("compose_answer", N.make_compose_answer())

    g.set_entry_point("load_training_context")
    g.add_edge("load_training_context", "route_intent")
    g.add_conditional_edges("route_intent", route_after_intent, {
        Intent.ASK_TODAY_TASK.value: "ask_today_task",
        Intent.ASK_STEP_KNOWLEDGE.value: "ask_step_knowledge",
        Intent.ASK_PROGRESS.value: "ask_progress",
        Intent.REQUEST_DIFFICULTY.value: "prepare_difficulty_proposal",
        Intent.UNKNOWN.value: "compose_answer",
    })
    g.add_edge("ask_today_task", "compose_answer")
    g.add_edge("ask_step_knowledge", "verify_citations")
    g.add_edge("verify_citations", "compose_answer")
    g.add_edge("ask_progress", "compose_answer")

    g.add_conditional_edges("prepare_difficulty_proposal", route_after_prepare, {
        "confirm": "human_confirm",
        "degrade": "compose_result",
    })
    g.add_conditional_edges("human_confirm", route_after_confirm, {
        "degrade": "compose_result",
        "write": "validate_and_commit",
        "end_without_write": "end_without_write",
        "recompose": "recompose",
    })
    g.add_conditional_edges("validate_and_commit", route_after_validate, {
        "read": "read_after_write",
        "degrade": "compose_result",
    })
    g.add_edge("read_after_write", "compose_result")
    for terminal in ("compose_answer", "compose_result", "end_without_write", "recompose"):
        g.add_edge(terminal, END)
    return g.compile(checkpointer=checkpointer)
