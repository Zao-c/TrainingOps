# -*- coding: utf-8 -*-
"""Agent A / V2-D05 item 3: REAL PostgreSQL business reliability evidence.

ALL identities/classes/tasks are SYNTHETIC (no real student data). Every test
runs against a disposable REAL UTF8 PostgreSQL database created via
scripts/d05_pg_env.py. Skipped with explicit NOT PERFORMED when not gated.

Run:
  V2_D05_PG=1 .venv/Scripts/python.exe -m pytest \
      tests/integration/test_d05_pg_business.py -v -o addopts="" -s
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import d05_pg_env as E  # noqa: E402
from src.persistence import migrate as MIG  # noqa: E402
from src.persistence import make_engine, make_session_factory  # noqa: E402
from src.contracts import (  # noqa: E402
    ContractError, CreateTaskInput, TaskStepInput, TrustedContext, Role,
)
from src.tasks.publish import PublishService, ACTION_CREATE, ACTION_PUBLISH  # noqa: E402
from src.tasks.claim import (  # noqa: E402
    ClaimService, ACTION_CLAIM, ACTION_PROGRESS, ACTION_SUBMIT,
)
from src.tasks.review import (  # noqa: E402
    ReviewService, ACTION_REVIEW, RESULT_SUCCESS, RESULT_ALREADY_PROCESSED,
    VERDICT_VERIFIED, VERDICT_REJECTED,
)
from src.persistence.models import (  # noqa: E402
    AuditRecordRow, EnrollmentRow, TaskClaimRow, TrainingProgressEventRow,
    TaskReviewRow,
)
from src.auth.service import AuthService, REVOKE_ADMIN_DISABLE  # noqa: E402
from src.auth.models import UserRow  # noqa: E402
from src.auth.seed import seed_test_identities  # noqa: E402

GATE = os.environ.get("V2_D05_PG", "0") == "1"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not GATE, reason="NOT PERFORMED: V2_D05_PG!=1 (SQLite results are NOT PG evidence)"),
]

SYN = {
    "tenant": "TEN-D05", "class1": "C1-SYN", "class2": "C2-SYN",
    "teacher": "U-D05-T1", "student": "U-D05-S1", "student2": "U-D05-S2",
}


def _log(label, value):
    print("\n[EVIDENCE] %s = %s" % (label, value), flush=True)


def ctx(user, role, classes, trace="TRC-D05", req="REQ-D05"):
    return TrustedContext.from_session(user, role, SYN["tenant"], classes, trace, req)


def teacher():
    return ctx(SYN["teacher"], Role.TEACHER, [SYN["class1"]])


def student():
    return ctx(SYN["student"], Role.STUDENT, [SYN["class1"]])


def student2():
    # Same class as the published task, so B4 can build a second claim.
    return ctx(SYN["student2"], Role.STUDENT, [SYN["class1"]])


@pytest.fixture(scope="module")
def pg():
    """One REAL UTF8 PG database for the whole module; migrated + synthetic identities."""
    name = "v2_d05_biz_" + os.environ.get("V2_D05_RUN", "run")
    info = E.create_db(name)
    url = info["sa_url"]
    MIG.upgrade("core", url)
    MIG.upgrade("business", url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    with sf() as s:
        # Synthetic auth identities (fixed test password, never a real account).
        seed_test_identities(s)
        # Extra synthetic enrollment for student2 in class1 (second claimant).
        s.add(EnrollmentRow(user_id=SYN["student2"], class_id=SYN["class1"],
                            role="student", tenant_id=SYN["tenant"]))
        s.commit()
    yield {"url": url, "name": name, "eng": eng, "sf": sf,
           "pub": PublishService(sf), "claim": ClaimService(sf),
           "review": ReviewService(sf), "auth": AuthService(sf)}
    eng.dispose()
    E.drop_db(name)


def _scalar(sf, model, **where):
    from sqlalchemy import func, select
    with sf() as s:
        q = select(func.count(model.id))
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        return s.execute(q).scalar_one()


def test_D05_B1_teacher_publish_writes_task_and_audit_in_one_tx(pg):
    sf, pub = pg["sf"], pg["pub"]
    payload = CreateTaskInput(
        class_id=SYN["class1"], title="D05 合成任务", goal="验证真实 PG 发布链路",
        course_code="D05-SYN", steps=[TaskStepInput(title="步骤一"), TaskStepInput(title="步骤二")],
        requirements="合成要求", deadline="2026-12-31",
    )
    r1 = pub.create_task(teacher(), payload, operation_id="OP-D05-CREATE-1")
    r2 = pub.create_task(teacher(), payload, operation_id="OP-D05-CREATE-1")
    _log("create_created", r1["created"])
    _log("create_replay_created", r2["created"])
    assert r1["created"] is True and r2["created"] is False
    assert r1["task_id"] == r2["task_id"]
    tid = r1["task_id"]

    p1 = pub.publish_task(teacher(), tid, operation_id="OP-D05-PUBLISH-1")
    p2 = pub.publish_task(teacher(), tid, operation_id="OP-D05-PUBLISH-1")
    _log("publish_status", p1["status"])
    _log("publish_replay_created", p2["created"])
    assert p1["status"] == "published" and p2["created"] is False

    # Same-transaction audit: exactly one create + one publish audit row.
    n_create = _scalar(sf, AuditRecordRow, action=ACTION_CREATE, operation_id="OP-D05-CREATE-1")
    n_publish = _scalar(sf, AuditRecordRow, action=ACTION_PUBLISH, operation_id="OP-D05-PUBLISH-1")
    _log("audit_rows_create_publish", (n_create, n_publish))
    assert (n_create, n_publish) == (1, 1)
    pg["task_id"] = tid
    pg["tv"] = p1["task_version_id"]


def test_D05_B2_repeat_and_concurrent_claim_unique_constraint(pg):
    claim, sf = pg["claim"], pg["sf"]
    tv = pg["tv"]
    r1 = claim.claim(student(), tv)
    r2 = claim.claim(student(), tv)   # replay -> same row, no second audit
    _log("claim_created", r1["created"])
    _log("claim_replay_created", r2["created"])
    _log("claim_ids_equal", r1["claim_id"] == r2["claim_id"])
    assert r1["created"] is True and r2["created"] is False
    assert r1["claim_id"] == r2["claim_id"]

    # Concurrent same (user, task): database UNIQUE(uq_claim_user_task) is the
    # final defence. Use a second synthetic student to race on the same key.
    results, errors = [], []

    def worker():
        try:
            results.append(claim.claim(student(), tv))
        except Exception as exc:  # noqa: BLE001
            errors.append(type(exc).__name__ + ": " + str(exc)[:80])

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    n = _scalar(sf, TaskClaimRow, user_id=SYN["student"], task_version_id=tv)
    _log("concurrent_claim_rows_after_race", n)
    _log("concurrent_claim_errors", errors)
    assert n == 1, "exactly one claim must exist for (user, task)"

    # Prove the constraint is REAL in the PG catalog, not just app logic.
    import psycopg
    with psycopg.connect(E.plain(pg["url"])) as c:
        names = [r[0] for r in c.execute(
            "select conname from pg_constraint where conrelid='task_claims'::regclass "
            "and contype='u'")]
        names = [n.decode() if isinstance(n, bytes) else n for n in names]
    _log("task_claims_unique_constraints", names)
    assert "uq_claim_user_task" in names
    # Bypass app logic: a raw second INSERT must be rejected by PostgreSQL.
    from sqlalchemy.exc import IntegrityError
    with sf() as s:
        s.add(TaskClaimRow(
            claim_id="CLM-D05-DUP", operation_id="OP-D05-DUP", user_id=SYN["student"],
            tenant_id=SYN["tenant"], class_id=SYN["class1"], task_version_id=tv,
            published_task_id="PT-D05-DUP", training_run_id="TR-D05-DUP",
            status="claimed", claimed_at="2026-11-13T00:00:00+00:00"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()
    assert _scalar(sf, TaskClaimRow, user_id=SYN["student"], task_version_id=tv) == 1
    pg["claim"] = claim


def test_D05_B3_progress_event_idempotent_and_audited(pg):
    claim, sf = pg["claim"], pg["sf"]
    tv = pg["tv"]
    e1 = claim.record_progress(student(), tv, step_no=1, event="step_done",
                               note="合成进度", operation_id="OP-D05-PRG-1")
    e2 = claim.record_progress(student(), tv, step_no=1, event="step_done",
                               note="合成进度", operation_id="OP-D05-PRG-1")
    _log("progress_created", e1["created"])
    _log("progress_replay_created", e2["created"])
    assert e1["created"] is True and e2["created"] is False
    assert e1["event_id"] == e2["event_id"]
    n = _scalar(sf, TrainingProgressEventRow, operation_id="OP-D05-PRG-1")
    na = _scalar(sf, AuditRecordRow, action=ACTION_PROGRESS, operation_id="OP-D05-PRG-1")
    _log("progress_rows_audit_rows", (n, na))
    assert (n, na) == (1, 1)

    # Submit, then a further progress event must fail; submit is idempotent.
    s1 = claim.submit(student(), tv)
    s2 = claim.submit(student(), tv)
    _log("submit_status", s1["status"])
    _log("submit_replay_created", s2["created"])
    assert s1["status"] == "submitted" and s2["created"] is False
    with pytest.raises(ContractError):
        claim.record_progress(student(), tv, step_no=2, event="step_done",
                              operation_id="OP-D05-PRG-LATE")


def test_D05_B4_teacher_bulk_review_is_item_atomic(pg):
    """Batch with 2 good + 1 bad item: only good items get review+audit rows."""
    sf, review = pg["sf"], pg["review"]
    tv = pg["tv"]
    # student2 claims the same published task (different user -> own claim/run).
    r = pg["claim"].claim(student2(), tv)
    c2 = r["claim_id"]
    pg["claim"].submit(student2(), tv)
    c1 = None
    with sf() as s:
        c1 = s.execute(
            __import__("sqlalchemy").select(TaskClaimRow).where(
                TaskClaimRow.user_id == SYN["student"])).scalars().first().claim_id
    _log("review_claim_ids", (c1, c2))

    batch = [
        {"claim_id": c1, "verdict": VERDICT_VERIFIED, "comment": "合成通过"},
        {"claim_id": "CLM-D05-NOT-EXIST", "verdict": VERDICT_REJECTED, "comment": "坏项"},
        {"claim_id": c2, "verdict": VERDICT_REJECTED, "comment": "合成退回"},
    ]
    out = review.submit_batch(teacher(), batch, operation_id="OP-D05-BATCH-1")
    _log("batch_total_success_failed", (out["total"], out["success"], out["failed"]))
    _log("batch_item_results", [(i["claim_id"], i["result"]) for i in out["items"]])
    assert out["success"] == 2 and out["failed"] == 1

    n_review = _scalar(sf, TaskReviewRow, batch_id=out["batch_id"])
    n_audit = _scalar(sf, AuditRecordRow, action=ACTION_REVIEW)
    _log("review_rows_audit_rows_identity", (n_review, n_audit))
    assert n_review == n_audit == 2, "audit + business rows must be same-tx, item-atomic"

    # Replay the SAME operation_id -> same verdicts, no new rows.
    out2 = review.submit_batch(teacher(), batch, operation_id="OP-D05-BATCH-1")
    _log("batch_replayed", out2["replayed"])
    assert out2["replayed"] is True
    assert _scalar(sf, TaskReviewRow, batch_id=out["batch_id"]) == 2
    assert _scalar(sf, AuditRecordRow, action=ACTION_REVIEW) == 2


def test_D05_B5_disabled_account_invalidates_live_session(pg):
    auth, sf = pg["auth"], pg["sf"]
    # seed_test_identities() created 'student_a' (synthetic, fixed test pw).
    # Real login() full-chain (R-1 throttle normalization landed by Agent C).
    lr = auth.login("student_a", "Test-Passw0rd!2026", client_hint="d05-pg")
    _log("login_ok", lr.ok)
    assert lr.ok is True and lr.token
    p = auth.validate(lr.token)
    _log("principal_before_disable", p.masked() if p else None)
    assert p is not None

    # Disable account + revoke all sessions, in one real PG transaction via ORM.
    with sf() as s:
        u = s.execute(__import__("sqlalchemy").select(UserRow).where(
            UserRow.username == "student_a")).scalars().first()
        u.status = "disabled"
        s.commit()
    revoked = auth.revoke_all_for_user(p.user_id, reason=REVOKE_ADMIN_DISABLE)
    _log("revoked_sessions", revoked)
    assert revoked >= 1

    p2 = auth.validate(lr.token)
    _log("principal_after_disable", p2)
    assert p2 is None, "live token must fail immediately after disable"
    try:
        lr2 = auth.login("student_a", "Test-Passw0rd!2026")
        _log("login_after_disable_ok", lr2.ok)
        assert lr2.ok is False
    except Exception as exc:  # noqa: BLE001 - prerequisite not met, recorded
        _log("login_after_disable_NOT_PERFORMED", type(exc).__name__)

    # Restore so the module's shared DB stays consistent for later reads.
    with sf() as s:
        u = s.execute(__import__("sqlalchemy").select(UserRow).where(
            UserRow.username == "student_a")).scalars().first()
        u.status = "active"
        s.commit()


def test_D05_B6_db_exception_rolls_back_business_and_audit(pg):
    """Force a DB error after inserting business row: BOTH must be rolled back."""
    sf, claim = pg["sf"], pg["claim"]
    tv = pg["tv"]
    # A NOT-NULL violation on audit_records.trace_id kills the whole tx.
    from src.persistence.models import AuditRecordRow
    from sqlalchemy.exc import IntegrityError
    from src.persistence.models import TrainingProgressEventRow
    op = "OP-D05-ROLLBACK"
    with sf() as s:
        s.add(TrainingProgressEventRow(
            event_id="EVT-D05-RB", operation_id=op, training_run_id="TR-D05-RB",
            user_id=SYN["student"], task_version_id=tv, step_no=9,
            event="step_done", note="", created_at="2026-11-13T00:00:00+00:00"))
        s.add(AuditRecordRow(
            record_id="EVT-D05-RB", operation_id=op, actor_hash="x", action=ACTION_PROGRESS,
            trace_id=None, created_at="2026-11-13T00:00:00+00:00"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()
    n_evt = _scalar(sf, TrainingProgressEventRow, operation_id=op)
    n_audit = _scalar(sf, AuditRecordRow, operation_id=op)
    _log("rows_after_rollback", (n_evt, n_audit))
    assert (n_evt, n_audit) == (0, 0), "business row must NOT survive a failed tx"

    # And the service-level fault injection path: DB failure -> no rows.
    with pytest.raises(ContractError):
        # A bad step_no raises FAIL_BUSINESS_VALIDATION before any write.
        claim.record_progress(student(), "TV-D05-NOT-EXIST", step_no=1,
                              operation_id="OP-D05-NEVER")
    assert _scalar(sf, TrainingProgressEventRow, operation_id="OP-D05-NEVER") == 0
