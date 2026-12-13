"""REAL PostgreSQL integration tests (Round 9).

These are NOT local substitutes. They run only when a real PostgreSQL is
explicitly configured AND V2_PG_ITEST=1; otherwise every test is SKIPPED with an
explicit "NOT PERFORMED" reason so a SQLite run can never be mistaken for real
PostgreSQL evidence (HALT-4).

Required environment (see docs/specs/phase-01-postgresql-integration-plan.md):
    V2_PG_CORE_DSN=postgresql+psycopg://user:pw@127.0.0.1:5433/v2_pg_itest
    V2_PG_BIZ_DSN=postgresql+psycopg://user:pw@127.0.0.1:5433/v2_pg_biz
    V2_PG_CKPT_DSN=postgresql://user:pw@127.0.0.1:5433/v2_pg_itest
    V2_PG_ITEST=1

Run: .venv/Scripts/python.exe -m pytest tests/integration -q -o addopts=""
"""
import json
import os
import subprocess
import sys
import threading

import pytest

from src.contracts import ContractError, FailCode, Proposal, Role, TrustedContext

CORE_DSN = os.environ.get("V2_PG_CORE_DSN", "")
BIZ_DSN = os.environ.get("V2_PG_BIZ_DSN", "")
CKPT_DSN = os.environ.get("V2_PG_CKPT_DSN", "")
GATE = os.environ.get("V2_PG_ITEST", "0") == "1"

skip_reason = ("real PostgreSQL gated: V2_PG_*_DSN / V2_PG_ITEST not set "
               "-> NOT PERFORMED (SQLite results are NOT real-PG evidence)")

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not (GATE and CORE_DSN and BIZ_DSN), reason=skip_reason)]

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------------------------------------------------------------------------
# fixtures: real PG engines, schema recreated once, identities from TrustedContext
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def core_engine():
    from src.persistence import Base, init_db, make_engine, seed_synthetic_p01
    eng = make_engine(CORE_DSN)
    Base.metadata.drop_all(eng)
    init_db(eng, seed_synthetic_p01)
    return eng


@pytest.fixture(scope="session")
def biz_engine():
    from src.business import Base, init_db, make_engine, seed_business
    eng = make_engine(BIZ_DSN)
    Base.metadata.drop_all(eng)
    init_db(eng, seed_business)
    return eng


@pytest.fixture(scope="session")
def core_sf(core_engine):
    from src.persistence import make_session_factory
    return make_session_factory(core_engine)


@pytest.fixture(scope="session")
def biz_sf(biz_engine):
    from src.business import make_session_factory
    return make_session_factory(biz_engine)


@pytest.fixture()
def repo(core_sf):
    from src.persistence import TrainingRepository
    return TrainingRepository(core_sf)


@pytest.fixture()
def services(biz_sf):
    from src.business import AnomalyService, BookingService, VerificationService
    return {"v": VerificationService(biz_sf), "a": AnomalyService(biz_sf),
            "b": BookingService(biz_sf), "sf": biz_sf}


SYN = {"tenant": "TEN-SYN", "class_1": "C1-SYN", "class_2": "C2-SYN",
       "student_a": "U-SYN-A", "student_b": "U-SYN-B", "teacher": "U-SYN-T1",
       "task_version": "TV-SYN-001", "run_a": "TR-SYN-A", "run_b": "TR-SYN-B"}


def student_a():
    return TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-PG-A", "REQ-PG-A")


def student_b():
    return TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                       [SYN["class_2"]], "TRC-PG-B", "REQ-PG-B")


def teacher_c1():
    return TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-PG-T", "REQ-PG-T")


def mkproposal(op):
    return Proposal(proposal_id="PR-PG-" + op[-6:], operation_id=op, proposal_version=1,
                    training_run_id=SYN["run_a"], normalized_summary="第二步轨迹规划不会（PG 真实库）",
                    evidence_refs=["EV-SYN-001"], owner_user_id=SYN["student_a"],
                    task_version_id=SYN["task_version"])


# ---------------------------------------------------------------------------
# PG1: it really is PostgreSQL, and the seed is idempotent
# ---------------------------------------------------------------------------
def test_PG1_real_server_and_idempotent_seed(core_sf):
    from sqlalchemy import text
    from src.persistence import seed_synthetic_p01
    with core_sf() as s:
        ver = s.execute(text("select version()")).scalar()
        assert ver.startswith("PostgreSQL 16"), ver
        tables = {r[0] for r in s.execute(text(
            "select tablename from pg_tables where schemaname='public'"))}
        assert {"training_runs", "difficulty_records", "audit_records"} <= tables
        before = s.execute(text("select count(*) from training_runs")).scalar()
        # The synthetic seed ships TWO runs (TR-SYN-A for C1, TR-SYN-B for C2);
        # what matters here is that a second seed inserts nothing.
        assert before == 2, before
        seed_synthetic_p01(s)  # second seed must be a no-op
        s.commit()
        after = s.execute(text("select count(*) from training_runs")).scalar()
        assert after == before


# ---------------------------------------------------------------------------
# PG2/PG3/PG4: F04 idempotency, F05 rollback, F06 lost response - on real PG
# ---------------------------------------------------------------------------
def test_PG2_F04_idempotent_one_row_one_audit(repo):
    op = "OP-PG-F04"
    r1 = repo.commit_difficulty(ctx=student_a(), proposal=mkproposal(op), trace_id="TRC-PG-1")
    r2 = repo.commit_difficulty(ctx=student_a(), proposal=mkproposal(op), trace_id="TRC-PG-2")
    assert r1.created is True and r2.created is False
    assert r1.record_id == r2.record_id
    assert repo.find_by_operation_id(op).record_id == r1.record_id


def test_PG3_F05_before_commit_rolls_back_both_tables(repo):
    op = "OP-PG-F05"
    with pytest.raises(ContractError) as ei:
        repo.commit_difficulty(ctx=student_a(), proposal=mkproposal(op),
                               trace_id="TRC-PG-3", fault="before_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    assert repo.find_by_operation_id(op) is None
    from sqlalchemy import func, select
    from src.persistence import AuditRecordRow
    with repo.Session() as s:
        assert s.execute(select(func.count(AuditRecordRow.id)).where(
            AuditRecordRow.operation_id == op)).scalar_one() == 0


def test_PG4_F06_after_commit_lost_response_readback(repo):
    op = "OP-PG-F06"
    with pytest.raises(ContractError) as ei:
        repo.commit_difficulty(ctx=student_a(), proposal=mkproposal(op),
                               trace_id="TRC-PG-4", fault="after_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    got = repo.find_by_operation_id(op)          # committed, response lost
    assert got is not None and got.status == "student_reported"
    again = repo.commit_difficulty(ctx=student_a(), proposal=mkproposal(op), trace_id="TRC-PG-5")
    assert again.created is False and again.record_id == got.record_id


# ---------------------------------------------------------------------------
# PG5: permission isolation is enforced by the server, on real PG
# ---------------------------------------------------------------------------
def test_PG5_permission_isolation(repo):
    with pytest.raises(ContractError) as ei:
        repo.get_training_progress(student_b(), SYN["run_a"])       # cross-student
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    repo.get_training_progress(teacher_c1(), SYN["run_a"])          # teacher of C1 ok
    with pytest.raises(ContractError) as ei:
        repo.get_training_progress(teacher_c1(), SYN["run_b"])      # F10 other class
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as ei:
        repo.get_lesson_task(student_b())                           # no C1 task
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# PG6/PG7: the UNIQUE constraint is the database's, not the application's
# ---------------------------------------------------------------------------
def test_PG6_database_unique_constraint_is_real(core_sf, repo):
    op = "OP-PG-UNIQ"
    repo.commit_difficulty(ctx=student_a(), proposal=mkproposal(op), trace_id="TRC-PG-6")
    from sqlalchemy.exc import IntegrityError
    from src.persistence import DifficultyRecordRow
    with core_sf() as s:                     # bypass all app logic on purpose
        s.add(DifficultyRecordRow(record_id="DR-PG-DUP", training_run_id=SYN["run_a"],
                                  operation_id=op, summary="dup", evidence_refs_json="[]",
                                  status="student_reported", proposal_version=1,
                                  created_at="2026-11-08T00:00:00+00:00"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()


def test_PG7_concurrent_same_operation_id_single_row(repo):
    op = "OP-PG-RACE"
    results, errors = [], []

    def worker(tag):
        try:
            results.append(repo.commit_difficulty(ctx=student_a(),
                                                  proposal=mkproposal(op), trace_id=tag))
        except Exception as exc:            # noqa: BLE001 - recorded, then asserted
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=("TRC-PG-R%d" % i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    from sqlalchemy import func, select
    from src.persistence import DifficultyRecordRow
    with repo.Session() as s:
        n = s.execute(select(func.count(DifficultyRecordRow.id)).where(
            DifficultyRecordRow.operation_id == op)).scalar_one()
    assert n == 1, "expected exactly one business row, got %d (errors=%r)" % (n, errors)
    ids = {r.record_id for r in results}
    assert len(ids) == 1, "both callers must get the same record_id, got %r" % (ids,)


# ---------------------------------------------------------------------------
# PG8/PG9: the Checkpoint really lands in PostgreSQL and survives a restart
# ---------------------------------------------------------------------------
def test_PG8_checkpoint_rows_written_to_postgres():
    if not CKPT_DSN:
        pytest.skip("V2_PG_CKPT_DSN not set -> checkpoint-in-PG NOT PERFORMED")
    from src.agent.runner import run
    tid = "PG-CKPT-INPROC"
    out = run("start", "unused.db", "unused.ckpt", tid,
              message="第二步还不会，帮我记录")
    assert out["next"] == ["human_confirm"], out
    baseline = out["difficulty_count"]
    op = out["operation_id"]
    assert op.startswith("OP-SYN-")
    import psycopg
    dsn = CKPT_DSN.replace("postgresql+psycopg://", "postgresql://").replace(
        "postgres://", "postgresql://")
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("select count(*) from checkpoints where thread_id = %s", (tid,))
            assert cur.fetchone()[0] >= 1, "no checkpoint row in PostgreSQL"
    # a brand-new checkpointer/connection resumes the same thread
    out2 = run("resume", "unused.db", "unused.ckpt", tid, confirm_action="CONFIRM")
    assert out2["operation_id"] == op, "resume must reuse the same operation_id"
    assert out2["created"] is True and out2["readback_found"] is True
    assert out2["difficulty_count"] == baseline + 1


def test_PG9_two_real_processes_share_postgres_checkpoint():
    if not CKPT_DSN:
        pytest.skip("V2_PG_CKPT_DSN not set -> cross-process PG recovery NOT PERFORMED")
    env = dict(os.environ)
    env["V2_PG_CORE_DSN"] = CORE_DSN
    env["V2_PG_BIZ_DSN"] = BIZ_DSN
    env["V2_PG_CKPT_DSN"] = CKPT_DSN
    env["V2_PG_ITEST"] = "1"
    tid = "PG-CKPT-2PROC"
    base = [sys.executable, os.path.join(ROOT, "scripts", "agent_turn.py"),
            "--biz-db", "unused.db", "--ckpt-db", "unused.ckpt", "--thread-id", tid]

    def call(args):
        cp = subprocess.run(base + args, cwd=ROOT, env=env, capture_output=True, text=True)
        assert cp.returncode == 0, cp.stderr[-2000:]
        lines = [ln for ln in cp.stdout.strip().splitlines() if ln.startswith("{")]
        assert lines, cp.stdout[-1000:]
        return json.loads(lines[-1])

    r1 = call(["--mode", "start", "--message", "第二步还不会，帮我记录"])
    assert r1["next"] == ["human_confirm"]
    baseline = r1["difficulty_count"]      # earlier tests share this real DB
    op = r1["operation_id"]
    assert op.startswith("OP-SYN-")
    r2 = call(["--mode", "resume", "--confirm-action", "CONFIRM"])
    assert r2["operation_id"] == op, "resume must reuse the prepared operation_id"
    assert r2["created"] is True and r2["readback_found"] is True
    assert r2["difficulty_count"] == baseline + 1
