"""Real LOCAL SUBSTITUTE tests for transactions / idempotency / rollback / F06.

SQLite in-process, deterministic. NOT a real PostgreSQL E2E (HALT-4 open).
"""
import pytest
from src.contracts import (
    Role, TrustedContext, ContractError, FailCode, Proposal, DifficultyStatus,
)
from src.persistence import (
    make_engine, make_session_factory, init_db, seed_synthetic_p01,
    TrainingRepository, DifficultyRecordRow,
)
from src.persistence.seed import SYN


@pytest.fixture()
def repo():
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    return TrainingRepository(sf)


def student_a():
    return TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-A", "REQ-A")


def student_b():
    return TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                       [SYN["class_2"]], "TRC-B", "REQ-B")


def teacher():
    return TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-T", "REQ-T")


def mkproposal(op="OP-TEST-1", owner="U-SYN-A", run="TR-SYN-A"):
    return Proposal(proposal_id="PR-1", operation_id=op, proposal_version=1,
                    training_run_id=run, normalized_summary="第二步轨迹规划不会",
                    evidence_refs=["EV-SYN-001"], owner_user_id=owner,
                    task_version_id="TV-SYN-001")


def test_T_P1_authorized_task_current_version(repo):
    out = repo.get_lesson_task(student_a())
    assert out.task_version_id == SYN["task_version"]
    assert len(out.steps) == 3 and out.steps[2].title == "提交结果"
    with pytest.raises(ContractError) as ei:
        repo.get_lesson_task(student_b())  # C2 student has no C1 task
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_T_P2_permission_matrix(repo):
    repo.get_training_progress(student_a(), SYN["run_a"])  # owner ok
    with pytest.raises(ContractError) as ei:
        repo.get_training_progress(student_b(), SYN["run_a"])  # cross-student
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    repo.get_training_progress(teacher(), SYN["run_a"])  # teacher of C1 ok
    with pytest.raises(ContractError) as ei:
        repo.get_training_progress(teacher(), SYN["run_b"])  # F10: other class
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_T_P3_search_only_authorized_version(repo):
    out = repo.search_lesson_materials(student_a(), SYN["task_version"], "轨迹", 2)
    assert {e.evidence_id for e in out.evidences} <= {"EV-SYN-001", "EV-SYN-002"}
    assert "EV-SYN-WRONG" not in [e.evidence_id for e in out.evidences]
    with pytest.raises(ContractError) as ei:
        repo.search_lesson_materials(student_b(), SYN["task_version"], "x", 3)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_T_P5_F04_idempotent_single_row_and_audit(repo):
    ctx, p = student_a(), mkproposal()
    r1 = repo.commit_difficulty(ctx=ctx, proposal=p, trace_id="TRC-1")
    assert r1.created is True
    r2 = repo.commit_difficulty(ctx=ctx, proposal=p, trace_id="TRC-2")
    assert r2.created is False and r2.record_id == r1.record_id
    assert repo.count_difficulties() == 1
    assert repo.count_audits() == 1
    assert r1.status == "student_reported"  # F09 guard


def test_T_P6_F05_rollback_both_tables(repo):
    p = mkproposal(op="OP-F05")
    with pytest.raises(ContractError) as ei:
        repo.commit_difficulty(ctx=student_a(), proposal=p, trace_id="T",
                               fault="before_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    assert repo.count_difficulties() == 0 and repo.count_audits() == 0


def test_T_P7_F06_lost_response_then_readback(repo):
    p = mkproposal(op="OP-F06")
    with pytest.raises(ContractError):
        repo.commit_difficulty(ctx=student_a(), proposal=p, trace_id="T-F06",
                               fault="after_commit")
    found = repo.find_by_operation_id("OP-F06")
    assert found is not None and found.created is False
    assert repo.count_difficulties() == 1
    r = repo.commit_difficulty(ctx=student_a(), proposal=p, trace_id="T-RETRY")
    assert r.created is False and r.record_id == found.record_id
    assert repo.count_difficulties() == 1 and repo.count_audits() == 1


def test_T_P8_F09_no_teacher_verified_path(repo):
    p = mkproposal(op="OP-F09")
    r = repo.commit_difficulty(ctx=student_a(), proposal=p, trace_id="T")
    assert r.status == DifficultyStatus.STUDENT_REPORTED.value
    with repo.Session() as s:
        row = s.query(DifficultyRecordRow).filter_by(operation_id="OP-F09").one()
        assert row.status == "student_reported"


def test_T_P9_teacher_view_scope(repo):
    p = mkproposal(op="OP-VIEW")
    repo.commit_difficulty(ctx=student_a(), proposal=p, trace_id="T")
    rows = repo.list_difficulties_for_teacher(teacher(), SYN["class_1"])
    assert len(rows) == 1 and rows[0]["status"] == "student_reported"
    with pytest.raises(ContractError) as ei:
        repo.list_difficulties_for_teacher(teacher(), SYN["class_2"])
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
