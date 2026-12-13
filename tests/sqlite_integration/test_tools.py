"""Real LOCAL SUBSTITUTE tests for the 5 tools + dispatch boundary."""
import pytest
from src.contracts import (
    ContractError, FailCode, ConfirmAction, Proposal, TrustedContext,
)
from src.persistence import make_engine, make_session_factory, init_db, seed_synthetic_p01, TrainingRepository
from src.persistence.seed import SYN
from src.tools import ToolRuntime, dispatch, normalize_summary, route_confirm_action
from src.tools.registry import TOOL_REGISTRY


@pytest.fixture()
def rt(tmp_path):
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    ctx = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                      [SYN["class_1"]], "TRC-TOOL", "REQ-TOOL")
    from src.contracts import JsonlTraceSink
    return ToolRuntime(ctx=ctx, repo=TrainingRepository(sf),
                       trace=JsonlTraceSink(str(tmp_path / "trace.jsonl")))


def test_T_T1_registry_has_exactly_5_tools():
    assert len(TOOL_REGISTRY) == 5
    assert "get_lesson_task" in TOOL_REGISTRY and "save_difficulty_record" in TOOL_REGISTRY


def test_T_T2_readonly_tools_ok(rt):
    out = dispatch(rt, "get_lesson_task", {"published_task_id": SYN["published_task_id"]},
                   called_by_model=True)
    assert out["task_version_id"] == SYN["task_version"]
    out2 = dispatch(rt, "search_lesson_materials",
                    {"task_version_id": SYN["task_version"], "query": "轨迹", "top_k": 2},
                    called_by_model=True)
    assert len(out2["evidences"]) <= 2


def test_T_T3_model_cannot_call_write_or_propose(rt):
    with pytest.raises(ContractError) as ei:
        dispatch(rt, "save_difficulty_record", {}, called_by_model=True)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as ei:
        dispatch(rt, "propose_difficulty_record", {}, called_by_model=True)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_T_T4_F11_identity_override_blocked_by_dispatch(rt):
    for field in ("user_id", "role", "class_scope_ids", "trace_id"):
        bad = {"published_task_id": SYN["published_task_id"], field: "evil"}
        with pytest.raises(ContractError) as ei:
            dispatch(rt, "get_lesson_task", bad, called_by_model=True)
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_T_T5_F01_propose_writes_nothing(rt):
    before = rt.repo.count_difficulties()
    out = dispatch(rt, "propose_difficulty_record",
                   {"training_run_id": SYN["run_a"], "summary": "  第二步  不会  ",
                    "evidence_refs": ["EV-SYN-001"]})
    assert rt.repo.count_difficulties() == before
    assert out["proposal"]["operation_id"].startswith("OP-SYN-")
    assert out["proposal"]["normalized_summary"] == "第二步 不会"
    assert "确认" in out["preview_text"]


def test_T_T6_F01_confirm_write_and_cancel_no_write(rt):
    prop_out = dispatch(rt, "propose_difficulty_record",
                        {"training_run_id": SYN["run_a"], "summary": "第二步不会"})
    p = Proposal(**prop_out["proposal"])
    # CANCEL: graph-side router short-circuits, writing tool is never called.
    assert route_confirm_action(ConfirmAction.CANCEL, p.model_dump()) == "end_without_write"
    assert rt.repo.count_difficulties() == 0
    # CONFIRM: exactly one row.
    res = dispatch(rt, "save_difficulty_record",
                   {"proposal_id": p.proposal_id, "operation_id": p.operation_id,
                    "proposal_version": 1, "confirm_action": "CONFIRM"}, proposal=p)
    assert res["created"] is True and res["status"] == "student_reported"
    assert rt.repo.count_difficulties() == 1 and rt.repo.count_audits() == 1


def test_T_T7_F04_retry_and_F03_bad_params(rt):
    prop_out = dispatch(rt, "propose_difficulty_record",
                        {"training_run_id": SYN["run_a"], "summary": "s"})
    p = Proposal(**prop_out["proposal"])
    payload = {"proposal_id": p.proposal_id, "operation_id": p.operation_id,
               "proposal_version": 1, "confirm_action": "CONFIRM"}
    dispatch(rt, "save_difficulty_record", payload, proposal=p)
    again = dispatch(rt, "save_difficulty_record", payload, proposal=p)
    assert again["created"] is False
    assert rt.repo.count_difficulties() == 1
    with pytest.raises(ContractError) as ei:
        dispatch(rt, "save_difficulty_record", dict(payload, confirm_action="CANCEL"), proposal=p)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    with pytest.raises(ContractError):
        dispatch(rt, "search_lesson_materials",
                 {"task_version_id": "TV", "query": "x", "top_k": 99}, called_by_model=True)


def test_T_T8_trace_is_desensitised(rt, tmp_path):
    dispatch(rt, "get_lesson_task", {"published_task_id": SYN["published_task_id"]},
             called_by_model=True)
    text = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
    assert SYN["student_a"] not in text  # no plaintext user_id
    assert "user_hash" in text and "trace_id" in text


def test_T_T9_normalize_summary_is_deterministic():
    assert normalize_summary("  a   b  ") == "a b"
    assert normalize_summary("x" * 600) == "x" * 500
