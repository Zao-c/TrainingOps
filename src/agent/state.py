"""AgentState = EXACTLY the 7 frozen fields (docs/specs/contract-dictionary.md §4).

Transient per-node outputs live inside node_exec_info (one of the 7 fields),
so the checkpoint never grows extra top-level state keys and never copies
whole course materials or sensitive document bodies.
"""
from __future__ import annotations
from typing import Any, Dict, List, Optional, TypedDict

from src.contracts import ContractError, FailCode


class AgentState(TypedDict, total=False):
    intent: str
    training_run_id: Optional[str]
    task_version_id: Optional[str]
    evidence_refs: List[str]
    pending_proposal: Optional[Dict[str, Any]]
    error_code: Optional[str]
    node_exec_info: Dict[str, Any]


def info(state: AgentState, key: str, default: Any = None) -> Any:
    return (state.get("node_exec_info") or {}).get(key, default)


def with_info(state: AgentState, **updates: Any) -> Dict[str, Any]:
    """Return a state patch merging transient outputs into node_exec_info."""
    merged = dict(state.get("node_exec_info") or {})
    merged.update(updates)
    return {"node_exec_info": merged}


def error_patch(state: AgentState, exc: ContractError) -> Dict[str, Any]:
    """F08: classified failure, traceable, never a fabricated source."""
    patch = with_info(state, answer=("操作未完成（" + exc.fail_code.value + "）：" + exc.message))
    patch["error_code"] = exc.fail_code.value
    patch["evidence_refs"] = []
    return patch


def write_readback_patch(state: AgentState, readback: Any, found: bool,
                         *, error_code: FailCode = FailCode.FAIL_DB) -> Dict[str, Any]:
    """Report the write result separately from independent readback."""
    w = info(state, "write_output") or {}
    prefix = "已保存并从业务库读回：" if found else "写入已提交，独立读回待核验："
    status = w.get("status")
    answer = (prefix + "record_id=" + str(w.get("record_id"))
              + "，status=" + str(getattr(status, "value", status))
              + "，created=" + str(w.get("created"))
              + "，读回命中=" + str(found))
    patch = with_info(state, readback=readback, readback_found=found, answer=answer)
    if not found:
        patch["error_code"] = error_code.value
    return patch
