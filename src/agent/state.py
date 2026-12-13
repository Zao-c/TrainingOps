"""AgentState = EXACTLY the 7 frozen fields (docs/specs/contract-dictionary.md §4).

Transient per-node outputs live inside node_exec_info (one of the 7 fields),
so the checkpoint never grows extra top-level state keys and never copies
whole course materials or sensitive document bodies.
"""
from __future__ import annotations
from typing import Any, Dict, List, Optional, TypedDict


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
