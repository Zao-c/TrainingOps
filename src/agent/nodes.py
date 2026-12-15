"""Graph node factories — all business logic goes through the 5 frozen tools.

Hard constraint (V1.1 §2.1 / Spec §2.1): the model may select read-only tools
only; the write is performed by a deterministic route + business service.
"""
from __future__ import annotations
from typing import Any, Dict
from langgraph.types import interrupt

from src.contracts import (
    ContractError, FailCode, Intent, ConfirmAction, Proposal, DifficultyStatus,
)
from src.tools import dispatch, route_confirm_action
from src.tools.runtime import ToolRuntime
from .state import AgentState, info, with_info, error_patch as _error
from .intent_rules import DeterministicRouter
from .knowledge_nodes import make_ask_step_knowledge, make_verify_citations
from .write_router import NOTICE_KEY as WR_NOTICE_KEY  # leaf module: no cycle
from . import proposal_ownership as POWN  # leaf module: no cycle


# ---------- 1. load_training_context ----------
def make_load_training_context(runtime: ToolRuntime):
    def load_training_context(state: AgentState) -> Dict[str, Any]:
        # training_run_id / task_version_id are injected by the SERVER at entry.
        # They are never accepted from tool input (P01-F11).
        patch = with_info(state, entry="load_training_context",
                          user_message=info(state, "user_message", ""))
        runtime.emit(tool_name="", response_status="ok", validation_result="PASS",
                     node_name="load_training_context", **{"model_id": "n/a"})
        return patch
    return load_training_context


def _safety_patch(state: AgentState, notice: Any) -> Dict[str, Any]:
    """Only the 7th AgentState field; the NONE notice is never persisted."""
    from . import write_router as WR
    if isinstance(notice, dict) and notice.get("level") in ("STOP", "WARN"):
        return {WR.NOTICE_KEY: notice}
    return {}


def apply_safety_advisory(state: AgentState, answer: str) -> str:
    """Prepend the stop-and-contact-teacher line to a student-facing answer.

    Text only. It never claims the system stopped the machine, and it is added
    to every terminal answer so a read-only question about a smoking machine
    still carries the warning (Round-6 two-rule design, see write_router).
    """
    from . import write_router as WR
    notice = info(state, WR.NOTICE_KEY) or {}
    adv = (notice.get("advisory") or "") if isinstance(notice, dict) else ""
    if not adv or adv in (answer or ""):
        return answer
    return adv + "\n" + (answer or "")


def make_route_intent(router, anomaly_service=None):
    # Real-model routers expose classify_with_meta() for traceable evidence.
    # DeterministicRouter (the default) has only classify() -> identical old path.
    def route_intent(state: AgentState) -> Dict[str, Any]:
        msg = info(state, "user_message", "")
        # Round-6, PROGRAM-DIRECT rules. These run BEFORE any model call, so an
        # identity/parameter injection is refused by server code (never by a
        # coin-flip of the model) and the safety screen also runs before the
        # 4000-char model short-circuit (a long message cannot slip past it).
        from . import input_guard as IG
        from . import safety_screen as SS
        from . import write_router as WR
        from ..vision import features as VF
        escalation = info(state, "escalation_context")
        safety_text = "\n".join((msg, escalation["tried_methods"], escalation["student_note"])) if escalation else msg
        notice = SS.screen(safety_text)
        # Phase 02: the picture is an independent evidence source. It is merged
        # BEFORE the guard so an image-only danger still yields the STOP advisory
        # even when the student's sentence looks like a plain question.
        vision = WR.vision_from_state(state)
        vnotice = VF.vision_notice(vision) if vision else {}
        if vnotice:
            notice = VF.merge_notice(notice, vnotice)
        if info(state, "courseware_task") and (notice.get("tier") == "A" or notice.get("level") == "STOP"):
            return {"intent": Intent.UNKNOWN.value,
                    **with_info(state, route="program_direct", answer=SS.ADVISORY_STOP,
                                safety_notice=notice)}
        guard = IG.guard_input(msg, notice.get("tier", "NONE"))
        if guard.get("blocked"):
            meta = {"router_kind": "program_direct", "http_status": None,
                    "finish_reason": None, "model_tool_call": None,
                    "latency_ms": 0, "degraded": True,
                    "reason": guard.get("reason", ""), "model_write": None,
                    "input_guard": guard}
            patch = {"intent": Intent.UNKNOWN.value,
                     **with_info(state, route="program_direct", error_code=None,
                                 route_meta=meta, input_guard=guard)}
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
        if escalation:
            patch = {"intent": Intent.REQUEST_DIFFICULTY.value,
                     **with_info(state, route="program_direct", write_kind=WR.DIFFICULTY)}
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
        try:
            if hasattr(router, "classify_with_meta"):
                intent, meta = router.classify_with_meta(msg)
                if (info(state, "courseware_task")
                        and (intent == Intent.UNKNOWN or info(state, "courseware_lookup"))
                        and not (meta or {}).get("degraded")):
                    intent = Intent.ASK_STEP_KNOWLEDGE
                patch = {"intent": intent.value,
                         **with_info(state, route="ok", error_code=None, route_meta=meta)}
                decision = WR.derive_write_decision(intent.value, meta,
                                                    anomaly_service, msg, vision)
                wk = decision["write_kind"]
                if anomaly_service is not None:
                    # Round-5: persist the chosen write SUBTYPE inside the 7th
                    # AgentState field so a DIFFERENT-OS-process resume dispatches
                    # identically from the checkpoint (no --message on resume).
                    patch["node_exec_info"][WR.WRITE_KIND_KEY] = wk
                    if wk == WR.ANOMALY:
                        patch["node_exec_info"][WR.PAYLOAD_KEY] = \
                            WR.build_anomaly_payload(state, meta, decision, vision)
                # Round-6: a server-side safety keyword may PROMOTE a non-record
                # intent into the record flow (e.g. "机械臂刚才突然乱动" asked as
                # a knowledge question). Monotone: it can only add a record that
                # a HUMAN still has to confirm; it never writes by itself.
                if (wk == WR.ANOMALY and anomaly_service is not None
                        and intent.value != Intent.REQUEST_DIFFICULTY.value):
                    patch["intent"] = Intent.REQUEST_DIFFICULTY.value
                    patch["node_exec_info"]["route_meta"] = dict(
                        meta, intent_override="SAFETY_KEYWORD")
                patch["node_exec_info"].update(_safety_patch(state, notice))
                # Round-9 req.5: a DEGRADED router is a routing failure, which is
                # a different thing from "retrieval found nothing". Label it so
                # the UI/JSON can tell a student the truth about which happened.
                if isinstance(meta, dict) and meta.get("degraded"):
                    patch["node_exec_info"]["failure_kind"] = "ROUTER_DEGRADED"
                    patch["node_exec_info"]["failure_reason"] = meta.get("reason")
                return patch
            intent = router.classify(msg)
            if info(state, "courseware_task") and (intent == Intent.UNKNOWN or info(state, "courseware_lookup")):
                intent = Intent.ASK_STEP_KNOWLEDGE
            patch = {"intent": intent.value,
                     **with_info(state, route="ok", error_code=None)}
            if anomaly_service is not None:
                # Round-7: the deterministic router has no model subtype, so the
                # SAME ordered server rules (derive_write_decision with meta=None)
                # decide. A hard safety phrase may still PROMOTE the intent, but
                # the record is only a proposal: human_confirm is never skipped.
                decision = WR.derive_write_decision(intent.value, None,
                                                    anomaly_service, msg, vision)
                wk = decision["write_kind"]
                patch["node_exec_info"][WR.WRITE_KIND_KEY] = wk
                if wk == WR.ANOMALY:
                    patch["node_exec_info"][WR.PAYLOAD_KEY] = \
                        WR.build_anomaly_payload(state, None, decision, vision)
                    if intent.value != Intent.REQUEST_DIFFICULTY.value:
                        patch["intent"] = Intent.REQUEST_DIFFICULTY.value
                        patch["node_exec_info"]["intent_override"] = "SAFETY_KEYWORD"
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
        except Exception as exc:
            patch = {"intent": Intent.UNKNOWN.value,
                     **with_info(state, route="degraded", route_error=str(exc))}
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
    return route_intent


# ---------- 3. read-only branch nodes ----------
def make_ask_today_task(runtime: ToolRuntime):
    def ask_today_task(state: AgentState) -> Dict[str, Any]:
        try:
            task = info(state, "courseware_task")
            out = (dict(task, task_version_id=task["version_id"]) if task
                   else dispatch(runtime, "get_lesson_task", {}, called_by_model=True))
            return with_info(state, lesson_output=out,
                             answer=("今天的任务（" + out["task_version_id"] + "）：" + out["goal"]
                                     + "；共 " + str(len(out["steps"])) + " 步。"))
        except ContractError as exc:
            return _error(state, exc)
    return ask_today_task


def make_ask_progress(runtime: ToolRuntime):
    def ask_progress(state: AgentState) -> Dict[str, Any]:
        try:
            out = dispatch(runtime, "get_training_progress", {
                "training_run_id": state.get("training_run_id") or ""}, called_by_model=True)
            unresolved = [d["summary"] for d in out["unresolved_difficulties"]]
            return with_info(state, progress_output=out,
                             answer=("当前进度：" + out["self_reported_progress"]
                                     + "；未解决困难 " + str(len(unresolved)) + " 条"
                                     + ("（" + "、".join(unresolved) + "）" if unresolved else "")
                                     + "；已核验成果由教师独立写入，学生自报不会自动变为核验通过。"))
        except ContractError as exc:
            return _error(state, exc)
    return ask_progress


# ---------- 4. difficulty-proposal + human confirmation ----------
def make_prepare_difficulty_proposal(runtime: ToolRuntime):
    def prepare_difficulty_proposal(state: AgentState) -> Dict[str, Any]:
        escalation = info(state, "escalation_context")
        message = info(state, "user_message", "")
        kwargs = {}
        if escalation:
            message = escalation["student_note"] or escalation["tried_methods"] or "课件提示后仍需教师协助"
            kwargs = {"escalation_context": escalation, "task_version_id": state["task_version_id"]}
        try:
            out = dispatch(runtime, "propose_difficulty_record", {
                "training_run_id": state.get("training_run_id") or "",
                "summary": message[:200],
                "evidence_refs": list(state.get("evidence_refs") or []),
            }, **kwargs)
            # operation_id is generated HERE, server-side, 1:1 with the proposal.
            # On resume this node is NOT re-executed (checkpoint resumes at
            # human_confirm), so the operation_id stays stable (F07).
            return {"pending_proposal": out["proposal"],
                    **with_info(state, proposal_preview=out["preview_text"],
                                proposal_output=out)}
        except ContractError as exc:
            return _error(state, exc)
    return prepare_difficulty_proposal


def make_human_confirm(runtime: ToolRuntime):
    def human_confirm(state: AgentState) -> Dict[str, Any]:
        # No side effects before interrupt(): on resume this node re-runs, but
        # interrupt() returns the resume value instead of pausing again.
        proposal = state.get("pending_proposal") or {}
        prompt = {
            "kind": "HUMAN_CONFIRM_REQUIRED",
            "training_run_id": proposal.get("training_run_id", ""),
            "proposal_id": proposal.get("proposal_id", ""),
            "operation_id": proposal.get("operation_id", ""),
            "summary": proposal.get("normalized_summary", ""),
            "evidence_refs": proposal.get("evidence_refs", []),
            "proposal_version": proposal.get("proposal_version", 1),
            "preview": info(state, "proposal_preview", ""),
            "choices": ["CONFIRM", "MODIFY", "CANCEL"],
        }
        if proposal.get("escalation_context"):
            prompt["escalation_context"] = proposal["escalation_context"]
        # Round-6: the human sees the safety line INSIDE the confirmation prompt,
        # so a confirm/cancel decision is never taken without it. Extra keys here
        # are prompt payload, not AgentState schema.
        notice = info(state, WR_NOTICE_KEY) or {}
        if isinstance(notice, dict) and notice.get("level") in ("STOP", "WARN"):
            prompt["safety_notice"] = notice.get("level")
            prompt["advisory"] = notice.get("advisory", "")
            prompt["safety_matched"] = list(notice.get("matched") or [])
            prompt["safety_negated"] = bool(notice.get("negated"))
        ans = interrupt(prompt)
        if isinstance(ans, dict):
            action = str(ans.get("confirm_action", ConfirmAction.CANCEL.value))
        else:
            action = str(ans)
        try:
            action = ConfirmAction(action).value
        except ValueError:
            action = ConfirmAction.CANCEL.value
        # ----------------------------------------------------------------------
        # A-D1 defence in depth (V2-R22C0-SECURITY): the API layer already rejects a
        # non-owner before resuming the graph. This second check protects any caller
        # that drives the compiled graph directly (scripts, future entry points) and
        # keeps the invariant close to the state transition it protects.
        #
        # Deliberately AFTER interrupt(): on resume interrupt() returns the resume
        # value without re-pausing, so a rejected caller still leaves the pending
        # proposal and checkpoint untouched - it never reaches a terminal node.
        # ----------------------------------------------------------------------
        #
        # R22C1: the decision itself lives in ONE place and is FAIL-CLOSED for
        # legacy checkpoints (no owner field) unless training_runs proves the
        # owner. C0 only checked when the field was present.
        allowed, evidence, why = POWN.authorize_proposal(
            proposal, runtime.ctx,
            core_session_factory=getattr(getattr(runtime, "repo", None), "Session", None))
        if not allowed:
            runtime.emit(tool_name="", response_status="confirm_rejected_non_owner",
                         validation_result="DENY", node_name="human_confirm",
                         training_run_id=proposal.get("training_run_id", ""),
                         operation_id=proposal.get("operation_id", ""))
            return _error(state, ContractError(
                FailCode.FAIL_AUTHZ, POWN.failure_message(why)))
        runtime.emit(tool_name="", response_status="confirm_" + action,
                     validation_result="PASS", node_name="human_confirm",
                     training_run_id=proposal.get("training_run_id", ""),
                     operation_id=proposal.get("operation_id", ""))
        return with_info(state, confirm_action=action, confirm_answer=ans)
    return human_confirm


def make_end_without_write(runtime: ToolRuntime):
    def end_without_write(state: AgentState) -> Dict[str, Any]:
        runtime.emit(tool_name="", response_status="cancelled",
                     validation_result="PASS", node_name="end_without_write")
        return with_info(state, answer="已取消保存，业务库没有任何新增记录（F01）。",
                         no_write=True)
    return end_without_write


def make_recompose(runtime: ToolRuntime):
    def recompose(state: AgentState) -> Dict[str, Any]:
        return with_info(state, answer="已按「修改」取消本次写入；请修改摘要后重新提出，确认前不会写入。",
                         no_write=True)
    return recompose


def make_validate_and_commit(runtime: ToolRuntime):
    def validate_and_commit(state: AgentState) -> Dict[str, Any]:
        prop_dict = state.get("pending_proposal")
        if not prop_dict:
            patch = with_info(state, answer="没有待确认提案，未写入。")
            patch["error_code"] = FailCode.FAIL_BUSINESS_VALIDATION.value
            return patch
        proposal = Proposal(**prop_dict)
        try:
            out = dispatch(runtime, "save_difficulty_record", {
                "proposal_id": proposal.proposal_id,
                "operation_id": proposal.operation_id,
                "proposal_version": proposal.proposal_version,
                "confirm_action": ConfirmAction.CONFIRM.value,
            }, proposal=proposal)
            return {"error_code": None, **with_info(state, write_output=out)}
        except ContractError as exc:
            return _error(state, exc)
    return validate_and_commit


def make_read_after_write(runtime: ToolRuntime):
    def read_after_write(state: AgentState) -> Dict[str, Any]:
        try:
            out = dispatch(runtime, "get_training_progress", {
                "training_run_id": state.get("training_run_id") or ""}, called_by_model=True)
            w = info(state, "write_output") or {}
            found = any(d["operation_id"] == w.get("operation_id")
                        for d in out["unresolved_difficulties"])
            return with_info(state, readback=out, readback_found=found,
                             answer=("已保存并从业务库读回：record_id=" + str(w.get("record_id"))
                                     + "，status=" + str(getattr(w.get("status"), "value", w.get("status")))
                                     + "，created=" + str(w.get("created"))
                                     + "，读回命中=" + str(found)))
        except ContractError as exc:
            return _error(state, exc)
    return read_after_write


def make_compose_result():
    def compose_result(state: AgentState) -> Dict[str, Any]:
        if info(state, "answer"):
            return {}
        w = info(state, "write_output")
        if w:
            return with_info(state, answer=apply_safety_advisory(
                state, "已保存（幂等结果 created=" + str(w["created"]) + "）。"))
        return with_info(state, answer=apply_safety_advisory(
            state, "写入未发生；错误类别=" + str(state.get("error_code"))))
    return compose_result


def make_compose_answer():
    def compose_answer(state: AgentState) -> Dict[str, Any]:
        if info(state, "answer"):
            return {}
        if state.get("intent") == Intent.UNKNOWN.value:
            # Round-9 req.5: tell the truth about WHY nothing happened. A broken
            # model call must not be described as "I didn't understand you".
            kind = info(state, "failure_kind")
            if kind == "ROUTER_DEGRADED":
                return with_info(state, answer=apply_safety_advisory(
                    state,
                    "DEGRADED · 真实模型这一轮没有成功返回，系统已降级为本地规则，并且没有猜测你的意图。"
                    "这句话没有被当作任何已授权操作，也没有写入任何数据。"
                    "你可以重试一次，或改用页面上的固定按钮（不依赖模型）。"))
            return with_info(state, answer=apply_safety_advisory(
                state, "我没有把这句话理解成已授权的操作，未调用任何写入，也未虚构资料来源。"))
        return with_info(state, answer=apply_safety_advisory(state, "已完成查询。"))
    return compose_answer
