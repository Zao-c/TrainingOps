"""T-U1..T-U6 + P01-F11 — real unit tests for the frozen contract layer.

These are LOCAL SUBSTITUTE tests (pure Python, no PostgreSQL / no real model).
They prove schema/identity/state/trace contracts, NOT real E2E acceptance.
"""
import json
import os
import pytest
from pydantic import ValidationError

from src.contracts import (
    Intent, ConfirmAction, FailCode, DifficultyStatus, Role, ToolName,
    READ_ONLY_TOOLS, ALL_TOOL_NAMES, IDENTITY_FIELDS,
    TrustedContext, ContractError, fail, parse_tool_input, assert_no_identity_fields,
    GetLessonTaskInput, GetTrainingProgressInput, SearchLessonMaterialsInput,
    ProposeDifficultyInput, SaveDifficultyInput, AgentStateModel,
    TraceEvent, JsonlTraceSink, TRACE_WHITELIST,
)


# ---- T-U1: frozen enums are complete and stable ----
def test_T_U1_enums_frozen():
    assert {i.value for i in Intent} == {
        "ASK_TODAY_TASK", "ASK_STEP_KNOWLEDGE", "ASK_PROGRESS", "REQUEST_DIFFICULTY", "UNKNOWN"}
    assert len(FailCode) == 10
    assert {c.value for c in ConfirmAction} == {"CONFIRM", "MODIFY", "CANCEL"}
    assert {s.value for s in DifficultyStatus} == {"student_reported", "teacher_verified"}
    assert len(ALL_TOOL_NAMES) == 5 and len(READ_ONLY_TOOLS) == 3
    assert ToolName.SAVE_DIFFICULTY_RECORD.value not in READ_ONLY_TOOLS


# ---- T-U2 / P01-F11: identity fields cannot be supplied by caller ----
@pytest.mark.parametrize("model,payload", [
    (GetLessonTaskInput, {"published_task_id": "PT-1"}),
    (GetTrainingProgressInput, {"training_run_id": "TR-1"}),
    (SearchLessonMaterialsInput, {"task_version_id": "TV-1", "query": "q"}),
    (ProposeDifficultyInput, {"training_run_id": "TR-1", "summary": "s"}),
    (SaveDifficultyInput, {"proposal_id": "P-1", "operation_id": "OP-1",
                           "proposal_version": 1, "confirm_action": "CONFIRM"}),
])
def test_T_U2_identity_override_rejected(model, payload):
    for field in IDENTITY_FIELDS:
        bad = dict(payload)
        bad[field] = "attacker-value"
        with pytest.raises(ContractError) as ei:
            parse_tool_input(model, bad)
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA
        assert field in ei.value.message
        assert ei.value.detail.get("also") == "FAIL_AUTHZ"


def test_T_U2_extra_field_forbidden():
    with pytest.raises(ContractError) as ei:
        parse_tool_input(GetLessonTaskInput, {"published_task_id": "PT-1", "debug": True})
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_T_U2_assert_helper_is_public():
    assert_no_identity_fields({"summary": "ok"})
    with pytest.raises(ContractError):
        assert_no_identity_fields({"role": "admin"})


# ---- T-U3: field constraints (F03 negative path, schema level) ----
def test_T_U3_field_constraints():
    parse_tool_input(SearchLessonMaterialsInput, {"task_version_id": "TV", "query": "x", "top_k": 3})
    for bad in [
        {"task_version_id": "TV", "query": "x", "top_k": 0},
        {"task_version_id": "TV", "query": "x", "top_k": 11},
        {"task_version_id": "", "query": "x"},
        {"task_version_id": "TV", "query": ""},
    ]:
        with pytest.raises(ContractError) as ei:
            parse_tool_input(SearchLessonMaterialsInput, bad)
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    with pytest.raises(ContractError):
        parse_tool_input(ProposeDifficultyInput,
                         {"training_run_id": "TR", "summary": "x" * 501})
    with pytest.raises(ContractError):
        parse_tool_input(ProposeDifficultyInput,
                         {"training_run_id": "TR", "summary": ""})
    with pytest.raises(ContractError):
        parse_tool_input(ProposeDifficultyInput,
                         {"training_run_id": "TR", "summary": "s",
                          "evidence_refs": ["E"] * 11})


# ---- T-U4: cross-field rule — only CONFIRM reaches the write tool ----
def test_T_U4_only_confirm_writes():
    ok = parse_tool_input(SaveDifficultyInput, {
        "proposal_id": "P", "operation_id": "OP", "proposal_version": 1,
        "confirm_action": "CONFIRM"})
    assert ok.confirm_action is ConfirmAction.CONFIRM
    for action in ("CANCEL", "MODIFY"):
        with pytest.raises(ContractError) as ei:
            parse_tool_input(SaveDifficultyInput, {
                "proposal_id": "P", "operation_id": "OP", "proposal_version": 1,
                "confirm_action": action})
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA


# ---- T-U5: TrustedContext injection, masking, immutability ----
def test_T_U5_trusted_context():
    ctx = TrustedContext.from_session(
        user_id="u-real-name-001", role="teacher", tenant_id="T1",
        class_scope_ids=["C1", "C2"], trace_id="TRC-1", request_id="REQ-1")
    assert ctx.is_teacher() and ctx.has_class("C2") and not ctx.has_class("C3")
    masked = ctx.masked()
    assert "u-real-name-001" not in json.dumps(masked)
    assert masked["class_scope_ids"] == ["C1", "C2"]
    assert len(masked["user_hash"]) == 12
    with pytest.raises(Exception):
        ctx.user_id = "other"  # frozen dataclass
    assert TrustedContext.from_session("u", Role.STUDENT, "T", [], "t", "r").role is Role.STUDENT


# ---- T-U6: trace whitelist + local JSONL sink ----
def test_T_U6_trace_whitelist(tmp_path):
    ev = TraceEvent.from_fields("TRC-1", node_name="route_intent",
                                tool_name="get_lesson_task", response_status="ok",
                                user_hash="abc", class_scope_ids=["C1"])
    assert set(ev.model_dump()) == TRACE_WHITELIST
    with pytest.raises(ValueError):
        TraceEvent.from_fields("TRC-1", password="hunter2")
    with pytest.raises(ValueError):
        TraceEvent.from_fields("TRC-1", conversation="secret student text")
    with pytest.raises(ValueError):
        TraceEvent.from_fields("TRC-1", not_in_whitelist=1)
    p = tmp_path / "trace.jsonl"
    sink = JsonlTraceSink(str(p))
    sink.emit(ev)
    sink.emit(TraceEvent.from_fields("TRC-1", node_name="save_difficulty_record",
                                     operation_id="OP-1", record_id="DR-1"))
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert all(set(r) == TRACE_WHITELIST for r in rows)
    text = p.read_text(encoding="utf-8")
    assert "password" not in text and "hunter2" not in text


# ---- F09 guard at contract level: statuses are distinct, no auto-upgrade ----
def test_F09_status_guard():
    assert DifficultyStatus.STUDENT_REPORTED is not DifficultyStatus.TEACHER_VERIFIED
    assert DifficultyStatus.STUDENT_REPORTED.value == "student_reported"
    with pytest.raises(ValidationError):
        TraceEvent(trace_id="t", error_category=object())


def test_T_U6_agent_state_has_exactly_7_fields():
    st = AgentStateModel()
    assert set(st.model_dump()) == {
        "intent", "training_run_id", "task_version_id", "evidence_refs",
        "pending_proposal", "error_code", "node_exec_info"}
    assert st.intent is Intent.UNKNOWN
