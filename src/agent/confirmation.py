"""困难与异常提案共用的人工确认流程。"""
from __future__ import annotations

from typing import Any, Dict

from langgraph.types import interrupt

from src.contracts import ConfirmAction, ContractError, FailCode
from src.tools.runtime import ToolRuntime
from .state import AgentState, info, with_info, error_patch
from . import proposal_ownership
from .write_router import NOTICE_KEY


def confirm_proposal(runtime: ToolRuntime, state: AgentState,
                     proposal: Dict[str, Any], prompt: Dict[str, Any]) -> Dict[str, Any]:
    """展示安全提示并等待人工决策，恢复后校验提案归属。"""
    notice = info(state, NOTICE_KEY) or {}
    if isinstance(notice, dict) and notice.get("level") in ("STOP", "WARN"):
        prompt.update(
            safety_notice=notice.get("level"),
            advisory=notice.get("advisory", ""),
            safety_matched=list(notice.get("matched") or []),
            safety_negated=bool(notice.get("negated")),
        )

    # 恢复时重入同一个节点，interrupt 返回用户决策。
    answer = interrupt(prompt)
    action = str(answer.get("confirm_action", ConfirmAction.CANCEL.value)
                 if isinstance(answer, dict) else answer)
    try:
        action = ConfirmAction(action).value
    except ValueError:
        action = ConfirmAction.CANCEL.value

    # 直接驱动图的调用者也须通过归属检查。
    allowed, _, detail = proposal_ownership.authorize_proposal(
        proposal, runtime.ctx,
        core_session_factory=getattr(getattr(runtime, "repo", None), "Session", None))
    runtime.emit(
        tool_name="", node_name="human_confirm",
        response_status="confirm_" + action if allowed else "confirm_rejected_non_owner",
        validation_result="PASS" if allowed else "DENY",
        training_run_id=prompt["training_run_id"],
        operation_id=prompt["operation_id"],
    )
    if not allowed:
        return error_patch(state, ContractError(
            FailCode.FAIL_AUTHZ, proposal_ownership.failure_message(detail)))
    return with_info(state, confirm_action=action, confirm_answer=answer)
