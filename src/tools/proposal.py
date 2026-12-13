"""#4 propose_difficulty_record — builds a proposal, writes NO business row.

operation_id is generated HERE (server side) and bound 1:1 to the proposal
(G3/G13). The proposal lives in the Checkpoint/State, not in the business DB.
"""
from __future__ import annotations
from src.shared.ids import new_business_id
import uuid
from typing import Any, Dict, Optional
from src.contracts import (
    ContractError, FailCode, parse_tool_input,
    ProposeDifficultyInput, ProposeDifficultyOutput, Proposal,
)
from .runtime import ToolRuntime


def normalize_summary(text: str) -> str:
    """Deterministic normalisation: trim, collapse whitespace, cap length."""
    return " ".join(text.split())[:500]


def propose_difficulty_record(runtime: ToolRuntime, payload: Dict[str, Any],
                              *, task_version_id: str = "",
                              escalation_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    args = parse_tool_input(ProposeDifficultyInput, payload)
    op_id = new_business_id("OP-SYN-")  # SERVER SIDE, not from caller
    prop = Proposal(
        proposal_id=new_business_id("PR-"),
        operation_id=op_id, proposal_version=1,
        training_run_id=args.training_run_id,
        normalized_summary=normalize_summary(args.summary),
        evidence_refs=list(args.evidence_refs),
        owner_user_id=runtime.ctx.user_id,
        task_version_id=task_version_id or "TV-SYN-001",
        escalation_context=escalation_context,
    )
    nl = chr(10)
    preview = nl.join([
        "待保存的困难（请确认）：",
        "- 训练运行：" + prop.training_run_id,
        "- 摘要：" + prop.normalized_summary,
        "- 证据引用：" + (", ".join(prop.evidence_refs) or "（无）"),
        "- 提案版本：v" + str(prop.proposal_version),
        "确认 / 修改 / 取消？确认前不会写入任何业务记录。",
    ])
    out = ProposeDifficultyOutput(proposal=prop, preview_text=preview)
    runtime.emit(tool_name="propose_difficulty_record", response_status="proposed",
                 validation_result="PASS", training_run_id=prop.training_run_id,
                 operation_id=op_id)
    return out.model_dump()
