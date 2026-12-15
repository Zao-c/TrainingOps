"""Anomaly-report write path as 4 SAME-NAMED LangGraph node factories.

Wired ONLY when build_graph(write_kind="anomaly", anomaly_service=...).
Reuses the difficulty path end_without_write / recompose / compose_result /
compose_answer nodes and ALL conditional edges, so the two-process SqliteSaver
recovery (test_F07) and the 120-test baseline stay intact.

IMPORTANT: no new Intent enum value is introduced. The REQUEST_DIFFICULTY
route is reused; the proposal payload distinguishes the bounded context.
"""
from __future__ import annotations
from typing import Any, Dict

from sqlalchemy.exc import SQLAlchemyError

from src.contracts import ConfirmAction, ContractError, FailCode
from src.tools.runtime import ToolRuntime
from .state import AgentState, info, with_info, error_patch as _error, write_readback_patch
from .confirmation import confirm_proposal

PAYLOAD_KEY = "anomaly_payload"

__all__ = ["make_anomaly_prepare", "make_anomaly_human_confirm",
           "make_anomaly_validate_and_commit", "make_anomaly_read_after_write"]


def _outcome_dict(wo) -> Dict[str, Any]:
    """WriteOutcome dataclass -> plain JSON-serializable dict for the checkpoint."""
    extra = dict(wo.extra or {})
    return {
        "record_id": wo.record_id,
        "operation_id": wo.operation_id,
        "created": wo.created,
        "status": wo.status,
        "trace_id": wo.trace_id,
        "category": extra.get("category", ""),
        "idempotent": bool(extra.get("idempotent", False)),
    }


def make_anomaly_prepare(service, runtime: ToolRuntime):
    """NODE NAME = prepare_difficulty_proposal (unchanged for checkpoint)."""
    def prepare_difficulty_proposal(state: AgentState) -> Dict[str, Any]:
        payload = info(state, PAYLOAD_KEY)
        if not payload:
            patch = with_info(state, answer="缺少异常上报内容，未写入。")
            patch["error_code"] = FailCode.FAIL_BUSINESS_VALIDATION.value
            return patch
        try:
            proposal = service.build_anomaly_proposal(runtime.ctx, payload)
            # operation_id generated HERE, server-side and 1:1 with the proposal.
            # On resume this node is NOT re-executed (checkpoint resumes at
            # human_confirm), so the idempotency key stays stable (F04/F07).
            return {"pending_proposal": proposal,
                    **with_info(state, proposal_preview=proposal["preview_text"],
                                proposal_output=proposal)}
        except ContractError as exc:
            return _error(state, exc)
    return prepare_difficulty_proposal


def make_anomaly_human_confirm(runtime: ToolRuntime):
    """NODE NAME = human_confirm. interrupt() BEFORE any write; resumes cleanly."""
    def human_confirm(state: AgentState) -> Dict[str, Any]:
        p = state.get("pending_proposal") or {}
        prompt = {
            "kind": "HUMAN_CONFIRM_REQUIRED",
            "write_kind": "anomaly",
            "training_run_id": p.get("reporter_run_id", ""),
            "proposal_id": p.get("operation_id", ""),
            "operation_id": p.get("operation_id", ""),
            "summary": p.get("normalized_description", ""),
            "category": p.get("category", ""),
            "severity": p.get("severity", 1),
            "evidence_refs": ([p["image_ref"]] if p.get("image_ref") else []),
            "proposal_version": 1,
            "preview": info(state, "proposal_preview", ""),
            "choices": list(p.get("confirm_choices") or ["CONFIRM", "MODIFY", "CANCEL"]),
        }
        return confirm_proposal(runtime, state, p, prompt)
    return human_confirm


def make_anomaly_validate_and_commit(service, runtime: ToolRuntime):
    """NODE NAME = validate_and_commit. Single-transaction + idempotent write."""
    def validate_and_commit(state: AgentState) -> Dict[str, Any]:
        proposal = state.get("pending_proposal")
        if not proposal:
            patch = with_info(state, answer="没有待确认提案，未写入。")
            patch["error_code"] = FailCode.FAIL_BUSINESS_VALIDATION.value
            return patch
        try:
            wo = service.commit_anomaly(runtime.ctx, proposal, ConfirmAction.CONFIRM.value)
            if wo is None:
                patch = with_info(state, answer="确认动作不是 CONFIRM，未写入。")
                patch["error_code"] = FailCode.FAIL_SCHEMA.value
                return patch
            return {"error_code": None,
                    **with_info(state, write_output=_outcome_dict(wo))}
        except ContractError as exc:
            return _error(state, exc)
    return validate_and_commit


def make_anomaly_read_after_write(service, runtime: ToolRuntime):
    """Read back the committed report by its operation ID."""
    def read_after_write(state: AgentState) -> Dict[str, Any]:
        w = info(state, "write_output") or {}
        op = w.get("operation_id")
        try:
            found = service.find_by_operation_id(op) if op else None
        except ContractError as exc:
            return write_readback_patch(state, None, False, error_code=exc.fail_code)
        except SQLAlchemyError:
            return write_readback_patch(state, None, False)
        hit = bool(found and found["operation_id"] == op
                   and found["record_id"] == w.get("record_id"))
        return write_readback_patch(state, found, hit)
    return read_after_write
