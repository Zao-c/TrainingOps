"""#5 save_difficulty_record — the ONLY business write.

CANCEL/MODIFY never reach this function: route_confirm_action decides first.
"""
from __future__ import annotations
from typing import Any, Dict
from src.contracts import (
    ConfirmAction, ContractError, FailCode, parse_tool_input,
    SaveDifficultyInput, SaveDifficultyOutput, Proposal, DifficultyStatus,
)
from .runtime import ToolRuntime


def route_confirm_action(action: ConfirmAction, proposal: Dict[str, Any]) -> str:
    """Deterministic graph-side routing BEFORE the write tool.

    Returns one of: "write" | "end_without_write" | "recompose".
    """
    if action is ConfirmAction.CANCEL:
        return "end_without_write"
    if action is ConfirmAction.MODIFY:
        return "recompose"
    return "write"


def save_difficulty_record(runtime: ToolRuntime, payload: Dict[str, Any],
                           *, proposal: Proposal, fault: str = None) -> Dict[str, Any]:
    args = parse_tool_input(SaveDifficultyInput, payload)
    # Cross-field checks that require the server-held proposal.
    if args.proposal_id != proposal.proposal_id:
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "proposal_id mismatch")
    if args.operation_id != proposal.operation_id:
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "operation_id mismatch")
    if args.proposal_version != proposal.proposal_version:
        raise ContractError(FailCode.FAIL_VERSION_CONFLICT, "proposal_version changed")
    if proposal.owner_user_id != runtime.ctx.user_id:
        raise ContractError(FailCode.FAIL_AUTHZ, "confirmer is not the proposal owner")
    result = runtime.repo.commit_difficulty(
        ctx=runtime.ctx, proposal=proposal, trace_id=runtime.ctx.trace_id, fault=fault)
    runtime.emit(tool_name="save_difficulty_record",
                 response_status="created" if result.created else "idempotent_hit",
                 validation_result="PASS", training_run_id=proposal.training_run_id,
                 operation_id=result.operation_id, record_id=result.record_id)
    return SaveDifficultyOutput(
        record_id=result.record_id, operation_id=result.operation_id,
        status=DifficultyStatus(result.status), created=result.created,
        trace_id=result.trace_id).model_dump()
