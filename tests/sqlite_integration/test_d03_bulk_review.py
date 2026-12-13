# -*- coding: utf-8 -*-
"""V2-D03-TEACHER-WORKBENCH / Agent B：教师批量核验 —— 真实 SQLite 单元测试。

覆盖 Lead 验收清单（docs/specs/D-03-BULK-REVIEW-CONTRACT.md）：
  1. 非教师（学生 token）->
403 整批拒绝，且不泄露任何 claim 是否存在
  2. 跨班 -> 该条 permission_denied，其余条照常（逐项原子）
  3. 重复批次幂等 -> replayed=true，回放首次 review_id，不新增行
  4. 已审记录再提交 -> already_processed，不写行不写审计
  5. 混合批次逐项原子 -> 3 条含 1 条非法，另 2 条必须落库（直读数据库断言行数）
  6. 并发（双线程/双 session）-> 只有一个 success，最终只有 1 行
  7. 审计行数一致 -> COUNT(audit TEACHER_REVIEW_TASK) == COUNT(task_review_records)
  8. claim_id 唯一约束生效（物理层）
  9. 状态冲突（未提交）-> status_conflict
 10. 绝不改写 task_claims.status / submitted_at

诚实声明：真实 SQLite 文件库 + 真实 SQLAlchemy 事务 + 真实 handler，
不是 Mock。它仍是 PostgreSQL 的 LOCAL SUBSTITUTE；真实 socket E2E 由别的
角色覆盖，本文件只证明服务层与 HTTP handler 语义。
"""
from __future__ import annotations

import os
import sys
import threading

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO_ROOT)

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from src.api.teacher_review_routes import TeacherReviewHandlers
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.persistence.db import Base, make_engine, make_session_factory
from src.persistence.models import (
    AuditRecordRow, TaskClaimRow, TaskReviewRow, TrainingProgressEventRow,
)
from src.persistence.seed import seed_synthetic_p01
from src.tasks.review import ACTION_REVIEW, ReviewService

CLASS_C1 = "C1-SYN"
CLASS_C2 = "C2-SYN"
TV_C1 = "TV-SYN-001"


def _ctx(user="U-SYN-T1", role=Role.TEACHER, scope=(CLASS_C1,), tag="1"):
    return TrustedContext.from_session(user, role, "TEN-SYN", list(scope),
                                       "TRC-" + tag, "REQ-" + tag)


def _teacher(scope=(CLASS_C1,), user="U-SYN-T1", tag="t1"):
    return _ctx(user=user, role=Role.TEACHER, scope=scope, tag=tag)


def _student():
    return _ctx(user="U-SYN-A", role=Role.STUDENT, scope=(CLASS_C1,), tag="s1")


def _add_claim(S, claim_id, *, user="U-SYN-A", class_id=CLASS_C1,
               status="submitted", task_version_id=None):
    """插入一条待核验的 claim。

    task_version_id 默认按 claim_id 派生：task_claims 有
    UNIQUE(user_id, task_version_id)，同一学生不可能在同一任务上有两条 claim。
    这些 claim 是「同一个班的不同学生 / 不同任务提交」，不是同一次提交。
    """
    task_version_id = task_version_id or ("TV-" + claim_id)
    with S() as s:
        s.add(TaskClaimRow(
            claim_id=claim_id, operation_id="OP-" + claim_id,
            user_id=user, tenant_id="TEN-SYN", class_id=class_id,
            task_version_id=task_version_id,
            published_task_id="PT-SYN-001", training_run_id="TR-" + claim_id,
            status=status, claimed_at="2026-11-01T00:00:00+00:00",
            submitted_at="2026-11-02T00:00:00+00:00" if status == "submitted" else None))
        s.commit()


@pytest.fixture()
def env(tmp_path):
    """真实 SQLite 文件库 + 种子数据 + handlers。"""
    url = "sqlite:///" + str(tmp_path / "core.db").replace(os.sep, "/")
    eng = make_engine(url)
    Base.metadata.create_all(eng)
    S = make_session_factory(eng)
    with S() as s:
        seed_synthetic_p01(s)
        s.commit()
    return S, TeacherReviewHandlers(S), ReviewService(S)


def _count_reviews(S):
    with S() as s:
        return int(s.execute(select(func.count(TaskReviewRow.id))).scalar_one())


def _count_review_audits(S):
    with S() as s:
        return int(s.execute(select(func.count(AuditRecordRow.id)).where(
            AuditRecordRow.action == ACTION_REVIEW)).scalar_one())


# ---------------------------------------------------------------------------
# 1. 非教师 -> 403 整批拒绝
# ---------------------------------------------------------------------------
def test_student_cannot_review_and_learns_nothing(env):
    S, h, svc = env
    _add_claim(S, "CLM-A")
    with pytest.raises(ContractError) as ei:
        svc.submit_batch(_student(), [{"claim_id": "CLM-A", "verdict": "verified"}],
                         operation_id="OP-X")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ

    # 不泄露存在性：不论 claim 存在与否，错误信息都一样。
    with pytest.raises(ContractError) as ei2:
        svc.submit_batch(_student(), [{"claim_id": "CLM-NO-SUCH", "verdict": "verified"}],
                         operation_id="OP-Y")
    assert ei2.value.fail_code is FailCode.FAIL_AUTHZ
    assert ei.value.message == ei2.value.message

    # 无任何写入
    assert _count_reviews(S) == 0
    assert _count_review_audits(S) == 0


# ---------------------------------------------------------------------------
# 2. 逐项原子：3 条含 1 条跨班 -> 另 2 条必须落库
# ---------------------------------------------------------------------------
def test_mixed_batch_is_per_item_atomic(env):
    S, h, svc = env
    _add_claim(S, "CLM-OK-1")
    _add_claim(S, "CLM-C2", user="U-SYN-B", class_id=CLASS_C2,
               task_version_id="TV-SYN-C2-001")
    _add_claim(S, "CLM-OK-2")

    out = svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-OK-1", "verdict": "verified", "comment": "轨迹正确"},
        {"claim_id": "CLM-C2", "verdict": "verified"},
        {"claim_id": "CLM-OK-2", "verdict": "rejected", "comment": "缺少第 3 步"},
    ], operation_id="OP-BATCH-MIX")

    assert out["total"] == 3
    assert out["success"] == 2
    assert out["permission_denied"] == 1
    results = {r["claim_id"]: r["result"] for r in out["items"]}
    assert results == {"CLM-OK-1": "success", "CLM-C2": "permission_denied",
                       "CLM-OK-2": "success"}

    # 契约 §1：必须直读数据库断言行数，不能只看返回体。
    with S() as s:
        rows = s.execute(select(TaskReviewRow).order_by(TaskReviewRow.id)).scalars().all()
        assert [r.claim_id for r in rows] == ["CLM-OK-1", "CLM-OK-2"]
        assert rows[0].verdict == "verified" and rows[0].comment == "轨迹正确"
        assert rows[1].verdict == "rejected"
        # 跨班那条既无行也无审计
        assert s.execute(select(func.count(TaskReviewRow.id)).where(
            TaskReviewRow.claim_id == "CLM-C2")).scalar_one() == 0
        assert s.execute(select(func.count(AuditRecordRow.id)).where(
            AuditRecordRow.record_id.in_([r.review_id for r in rows]))).scalar_one() == 2
    assert _count_review_audits(S) == 2


def test_one_bad_item_does_not_rollback_good_ones(env):
    """一条非法 verdict 只让自己 failed，后面合法的照常落库。"""
    S, h, svc = env
    _add_claim(S, "CLM-1")
    _add_claim(S, "CLM-2")
    out = svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-1", "verdict": "hacked_verdict"},
        {"claim_id": "CLM-2", "verdict": "verified"},
    ], operation_id="OP-BAD-VERDICT")
    assert out["failed"] == 1 and out["success"] == 1
    assert _count_reviews(S) == 1
    with S() as s:
        assert s.execute(select(TaskReviewRow)).scalars().one().claim_id == "CLM-2"


def test_comment_over_500_is_rejected_for_that_item_only(env):
    S, h, svc = env
    _add_claim(S, "CLM-LONG")
    _add_claim(S, "CLM-FINE")
    out = svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-LONG", "verdict": "verified", "comment": "x" * 501},
        {"claim_id": "CLM-FINE", "verdict": "verified", "comment": "y" * 500},
    ], operation_id="OP-LONG-COMMENT")
    assert out["failed"] == 1 and out["success"] == 1
    assert _count_reviews(S) == 1


def test_unknown_claim_is_failed_not_500(env):
    S, h, svc = env
    out = svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-GHOST", "verdict": "verified"}], operation_id="OP-GHOST")
    assert out["failed"] == 1
    assert out["items"][0]["result"] == "failed"
    assert "unknown claim_id" in out["items"][0]["message"]
    assert _count_reviews(S) == 0


# ---------------------------------------------------------------------------
# 3. 状态冲突 vs 已处理：两个不同事实
# ---------------------------------------------------------------------------
def test_unsubmitted_claim_is_status_conflict(env):
    S, h, svc = env
    _add_claim(S, "CLM-DRAFT", status="claimed")
    out = svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-DRAFT", "verdict": "verified"}], operation_id="OP-CONFLICT")
    assert out["status_conflict"] == 1
    assert out["success"] == 0
    assert _count_reviews(S) == 0


def test_already_reviewed_returns_already_processed_without_new_rows(env):
    S, h, svc = env
    _add_claim(S, "CLM-ONCE")
    first = svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-ONCE", "verdict": "verified", "comment": "ok"}],
        operation_id="OP-FIRST")
    assert first["success"] == 1
    assert _count_reviews(S) == 1 and _count_review_audits(S) == 1

    # 不同 operation_id 再提交同一条：already_processed，不写新行/新审计
    second = svc.submit_batch(_teacher(tag="t2"), [
        {"claim_id": "CLM-ONCE", "verdict": "rejected"}],
        operation_id="OP-SECOND")
    assert second["already_processed"] == 1
    assert second["success"] == 0
    assert second["items"][0]["verdict"] == "verified"   # 回显既有判定
    assert second["items"][0]["review_id"] == first["items"][0]["review_id"]
    assert _count_reviews(S) == 1
    assert _count_review_audits(S) == 1


def test_status_conflict_precedes_already_processed(env):
    """核验不改写 claim.status，所以已核验的 claim 仍是 submitted；
    但一条未提交的 claim 即便先有核验行也必须报 status_conflict（顺序即契约）。"""
    S, h, svc = env
    _add_claim(S, "CLM-ORDER", status="submitted")
    svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-ORDER", "verdict": "verified"}], operation_id="OP-ORDER-1")
    # 人为把 claim 改回未提交（模拟状态机异常）
    with S() as s:
        row = s.execute(select(TaskClaimRow).where(
            TaskClaimRow.claim_id == "CLM-ORDER")).scalars().one()
        row.status = "claimed"
        s.commit()
    out = svc.submit_batch(_teacher(tag="t2"), [
        {"claim_id": "CLM-ORDER", "verdict": "verified"}], operation_id="OP-ORDER-2")
    assert out["status_conflict"] == 1, "状态冲突必须优先于幂等查重"
    assert out["already_processed"] == 0


# ---------------------------------------------------------------------------
# 4. 请求层幂等：重复批次
# ---------------------------------------------------------------------------
def test_replayed_batch_returns_first_result_without_new_rows(env):
    S, h, svc = env
    _add_claim(S, "CLM-R1")
    _add_claim(S, "CLM-R2")
    items = [{"claim_id": "CLM-R1", "verdict": "verified"},
             {"claim_id": "CLM-R2", "verdict": "rejected"}]
    first = svc.submit_batch(_teacher(), items, operation_id="OP-REPLAY")
    assert first["replayed"] is False and first["success"] == 2
    n_rows, n_audits = _count_reviews(S), _count_review_audits(S)

    replay = svc.submit_batch(_teacher(tag="t2"), items, operation_id="OP-REPLAY")
    assert replay["replayed"] is True
    assert replay["success"] == 2
    assert replay["batch_id"] == first["batch_id"]
    assert [r["review_id"] for r in replay["items"]] ==         [r["review_id"] for r in first["items"]]
    assert _count_reviews(S) == n_rows == 2
    assert _count_review_audits(S) == n_audits == 2


# ---------------------------------------------------------------------------
# 5. 并发：双线程 / 双 session 只有一个成功
# ---------------------------------------------------------------------------
def test_concurrent_review_of_same_claim_yields_single_row(env):
    S, h, svc = env
    _add_claim(S, "CLM-RACE")
    results, errors = [], []

    def worker(tag):
        try:
            out = svc.submit_batch(
                _teacher(tag=tag),
                [{"claim_id": "CLM-RACE", "verdict": "verified"}],
                operation_id="OP-RACE-" + tag)
            results.append(out)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(str(i),)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, [repr(e) for e in errors]
    outcomes = [r["items"][0]["result"] for r in results]
    assert outcomes.count("success") == 1, outcomes
    assert outcomes.count("already_processed") == 3, outcomes
    # 物理防线：无论并发多少，只有一个核验行
    assert _count_reviews(S) == 1
    assert _count_review_audits(S) == 1
    review_ids = {r["items"][0]["review_id"] for r in results}
    assert len(review_ids) == 1


def test_integrity_error_fallback_returns_already_processed(env, monkeypatch):
    """确定性证明服务的 IntegrityError 回查分支真的可达。

    为什么需要这条：并发测试里「先查再插」有可能在 SQLite 写锁下自然串行化，
    于是就算唯一约束根本没被触发，测试照样通过 —— 那样我们就**没有**证明
    回查分支是对的，只是运气好。这里把 _classify 强制成「看起来没人核验过」
    （模拟两个线程同时通过查重），第二次 insert 必然撞 UNIQUE(claim_id)，
    必须回退成 already_processed 且不留第二行。
    """
    import src.tasks.review as R

    S, h, svc = env
    _add_claim(S, "CLM-FALLBACK")

    # 第一次正常写入
    first = svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-FALLBACK", "verdict": "verified"}],
        operation_id="OP-FB-1")
    assert first["success"] == 1

    # 之后每次 _classify 都返回 None（= 假装查重没命中），逼出 IntegrityError
    monkeypatch.setattr(R.ReviewService, "_classify",
                        lambda self, ctx, s, claim_id: None)
    second = svc.submit_batch(_teacher(tag="t2"), [
        {"claim_id": "CLM-FALLBACK", "verdict": "rejected"}],
        operation_id="OP-FB-2")
    assert second["items"][0]["result"] == "already_processed"
    assert second["items"][0]["review_id"] == first["items"][0]["review_id"]
    assert second["items"][0]["verdict"] == "verified"   # 回显首次判定
    # 关键：回滚掉了第二条插入，既没有第二行也没有第二条审计
    assert _count_reviews(S) == 1
    assert _count_review_audits(S) == 1


# ---------------------------------------------------------------------------
# 6. 物理唯一约束（绕过服务层直插）
# ---------------------------------------------------------------------------
def test_claim_id_unique_constraint_is_physical(env):
    S, h, svc = env
    _add_claim(S, "CLM-UNIQ")

    def _row(rid, op):
        return TaskReviewRow(
            review_id=rid, operation_id=op, batch_id="BT-X", claim_id="CLM-UNIQ",
            class_id=CLASS_C1, task_version_id=TV_C1, user_id="U-SYN-A",
            verdict="verified", comment="", reviewer_user_id="U-SYN-T1",
            reviewer_hash="deadbeef0000", created_at="2026-11-12T00:00:00+00:00")

    with S() as s:
        s.add(_row("RV-1", "OP-A"))
        s.commit()
    with pytest.raises(IntegrityError):
        with S() as s:
            s.add(_row("RV-2", "OP-B"))   # 同 claim_id -> 撞 UNIQUE
            s.commit()
    assert _count_reviews(S) == 1


def test_operation_id_unique_constraint_is_physical(env):
    S, h, svc = env
    _add_claim(S, "CLM-U1")
    _add_claim(S, "CLM-U2")
    with S() as s:
        s.add(TaskReviewRow(
            review_id="RV-A", operation_id="OP-SAME", batch_id="BT-1",
            claim_id="CLM-U1", class_id=CLASS_C1, task_version_id=TV_C1,
            user_id="U-SYN-A", verdict="verified", comment="",
            reviewer_user_id="U-SYN-T1", reviewer_hash="h1",
            created_at="2026-11-12T00:00:00+00:00"))
        s.commit()
    with pytest.raises(IntegrityError):
        with S() as s:
            s.add(TaskReviewRow(
                review_id="RV-B", operation_id="OP-SAME", batch_id="BT-1",
                claim_id="CLM-U2", class_id=CLASS_C1, task_version_id=TV_C1,
                user_id="U-SYN-A", verdict="verified", comment="",
                reviewer_user_id="U-SYN-T1", reviewer_hash="h1",
                created_at="2026-11-12T00:00:00+00:00"))
            s.commit()


# ---------------------------------------------------------------------------
# 7. 审计：行数恒等 + 脱敏 + 同事务
# ---------------------------------------------------------------------------
def test_audit_rows_always_equal_review_rows(env):
    S, h, svc = env
    for cid in ("CLM-A1", "CLM-A2", "CLM-A3"):
        _add_claim(S, cid)
    svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-A1", "verdict": "verified"},
        {"claim_id": "CLM-A2", "verdict": "rejected"},
        {"claim_id": "CLM-MISSING", "verdict": "verified"},
        {"claim_id": "CLM-A3", "verdict": "verified"},
    ], operation_id="OP-AUDIT")
    # 重复提交不写审计
    svc.submit_batch(_teacher(tag="t2"), [
        {"claim_id": "CLM-A1", "verdict": "rejected"}], operation_id="OP-AUDIT-2")

    n_reviews = _count_reviews(S)
    n_audits = _count_review_audits(S)
    assert n_reviews == 3
    assert n_audits == n_reviews, "审计行数必须恒等于核验行数"

    with S() as s:
        audits = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == ACTION_REVIEW)).scalars().all()
        review_ids = {r.review_id for r in s.execute(select(TaskReviewRow)).scalars().all()}
        assert {a.record_id for a in audits} == review_ids
        # actor_hash 脱敏：绝不出现明文教师 id
        assert all("U-SYN-T1" not in a.actor_hash for a in audits)
        assert all(a.actor_hash == _teacher().user_hash() for a in audits)


# ---------------------------------------------------------------------------
# 8. 绝不改写学生记录
# ---------------------------------------------------------------------------
def test_review_never_mutates_claim_or_progress(env):
    S, h, svc = env
    _add_claim(S, "CLM-PURE")
    with S() as s:
        before = s.execute(select(TaskClaimRow).where(
            TaskClaimRow.claim_id == "CLM-PURE")).scalars().one()
        snap = (before.status, before.submitted_at, before.claimed_at)
        n_progress_before = int(s.execute(
            select(func.count(TrainingProgressEventRow.id))).scalar_one())

    svc.submit_batch(_teacher(), [
        {"claim_id": "CLM-PURE", "verdict": "rejected", "comment": "退回"}],
        operation_id="OP-PURE")

    with S() as s:
        after = s.execute(select(TaskClaimRow).where(
            TaskClaimRow.claim_id == "CLM-PURE")).scalars().one()
        assert (after.status, after.submitted_at, after.claimed_at) == snap
        assert int(s.execute(
            select(func.count(TrainingProgressEventRow.id))).scalar_one()) == n_progress_before


# ---------------------------------------------------------------------------
# 9. 批次级参数校验 -> 400 语义
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("items", [[], "not-a-list", None])
def test_invalid_batch_shape_is_schema_error(env, items):
    S, h, svc = env
    with pytest.raises(ContractError) as ei:
        svc.submit_batch(_teacher(), items, operation_id="OP-SHAPE")
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_batch_over_100_items_is_schema_error(env):
    S, h, svc = env
    items = [{"claim_id": "CLM-%d" % i, "verdict": "verified"} for i in range(101)]
    with pytest.raises(ContractError) as ei:
        svc.submit_batch(_teacher(), items, operation_id="OP-TOO-BIG")
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    assert ei.value.detail.get("max_items") == 100


# ---------------------------------------------------------------------------
# 10. HTTP handler 语义
# ---------------------------------------------------------------------------
def test_http_batch_over_batch_route_returns_200(env):
    S, h, svc = env
    _add_claim(S, "CLM-H1")
    _add_claim(S, "CLM-C2H", user="U-SYN-B", class_id=CLASS_C2,
               task_version_id="TV-SYN-C2-001")
    status, body = h.dispatch("POST", "/api/teacher/reviews/batch", {}, _teacher(), {
        "operation_id": "OP-H1",
        "items": [{"claim_id": "CLM-H1", "verdict": "verified"},
                  {"claim_id": "CLM-C2H", "verdict": "verified"}]})
    assert status == 200 and body["ok"] is True
    assert body["success"] == 1 and body["permission_denied"] == 1
    assert len(body["items"]) == 2


def test_http_all_items_denied_still_200(env):
    """契约 §7.4：全部跨班 -> 仍是 200 + 逐条 permission_denied。"""
    S, h, svc = env
    _add_claim(S, "CLM-C2ONLY", user="U-SYN-B", class_id=CLASS_C2,
               task_version_id="TV-SYN-C2-001")
    status, body = h.dispatch("POST", "/api/teacher/reviews/batch", {}, _teacher(), {
        "operation_id": "OP-H2",
        "items": [{"claim_id": "CLM-C2ONLY", "verdict": "verified"}]})
    assert status == 200
    assert body["permission_denied"] == 1 and body["success"] == 0


def test_http_identity_field_in_body_is_400(env):
    S, h, svc = env
    for payload in (
        {"operation_id": "OP-X", "items": [{"claim_id": "C", "verdict": "verified"}],
         "user_id": "ATTACKER"},
        {"operation_id": "OP-X", "items": [{"claim_id": "C", "verdict": "verified"}],
         "role": "admin"},
    ):
        with pytest.raises(ContractError) as ei:
            h.dispatch("POST", "/api/teacher/reviews/batch", {}, _teacher(), payload)
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA
        leaked = ei.value.detail.get("leaked_identity_fields", [])
        assert "user_id" in leaked or "role" in leaked
    assert _count_reviews(S) == 0


def test_http_student_batch_is_403(env):
    S, h, svc = env
    _add_claim(S, "CLM-STU")
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/teacher/reviews/batch", {}, _student(), {
            "operation_id": "OP-STU",
            "items": [{"claim_id": "CLM-STU", "verdict": "verified"}]})
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert _count_reviews(S) == 0


def test_http_list_and_get_review(env):
    S, h, svc = env
    _add_claim(S, "CLM-L1")
    _add_claim(S, "CLM-L2")
    h.dispatch("POST", "/api/teacher/reviews/batch", {}, _teacher(), {
        "operation_id": "OP-LIST",
        "items": [{"claim_id": "CLM-L1", "verdict": "verified", "comment": "好"},
                  {"claim_id": "CLM-L2", "verdict": "rejected", "comment": "退回"}]})

    st, body = h.dispatch("GET", "/api/teacher/reviews", {}, _teacher(), {})
    assert st == 200 and body["count"] == 2
    assert {r["claim_id"] for r in body["reviews"]} == {"CLM-L1", "CLM-L2"}
    # 对外视图绝不含明文 user_id
    assert all("user_id" not in r and "reviewer_user_id" not in r
               for r in body["reviews"])

    st, body = h.dispatch("GET", "/api/teacher/reviews", {}, _teacher(),
                          {})
    st, filt = h.dispatch("GET", "/api/teacher/reviews",
                          {"status": "rejected"}, _teacher(), {})
    assert filt["count"] == 1 and filt["reviews"][0]["claim_id"] == "CLM-L2"

    st, one = h.dispatch("GET", "/api/teacher/reviews/CLM-L1", {}, _teacher(), {})
    assert st == 200
    assert one["review"]["verdict"] == "verified"
    assert one["review"]["comment"] == "好"
    assert one["review"]["reviewer_hash"] == _teacher().user_hash()
    assert one["review"]["created_at"]
    assert one["review"]["batch_id"]


def test_http_get_missing_review_is_404(env):
    """无核验行 -> 404，不是 verified=false 的假行（契约 §6.3）。"""
    S, h, svc = env
    _add_claim(S, "CLM-NOREVIEW")
    with pytest.raises(ContractError) as ei:
        h.dispatch("GET", "/api/teacher/reviews/CLM-NOREVIEW", {}, _teacher(), {})
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


def test_http_list_cross_class_filter_is_403(env):
    S, h, svc = env
    with pytest.raises(ContractError) as ei:
        h.dispatch("GET", "/api/teacher/reviews", {"class_id": CLASS_C2},
                   _teacher(scope=(CLASS_C1,)), {})
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_http_get_review_of_other_class_is_403(env):
    S, h, svc = env
    _add_claim(S, "CLM-OTH", user="U-SYN-B", class_id=CLASS_C2,
               task_version_id="TV-SYN-C2-001")
    # 由 C2 教师核验
    h.dispatch("POST", "/api/teacher/reviews/batch",
               {}, _teacher(scope=(CLASS_C2,), user="U-SYN-T2", tag="t2"), {
                   "operation_id": "OP-OTH",
                   "items": [{"claim_id": "CLM-OTH", "verdict": "verified"}]})
    with pytest.raises(ContractError) as ei:
        h.dispatch("GET", "/api/teacher/reviews/CLM-OTH", {}, _teacher(), {})
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 10.5 URL 解码（D-03-C 独立审查 C-SEC-2）
# ---------------------------------------------------------------------------
def test_http_get_review_decodes_url_escaped_claim_id(env):
    """路径段必须 URL 解码，与看板 /tasks/{task_id} 同口径。

    当前 claim_id 只含字母数字，但"现在不触发"不等于"将来不触发"：
    一旦 id 带 %2D 或空格，不解码就会查不到记录并误报 404。
    """
    S, h, svc = env
    _add_claim(S, "CLM-DECODE")
    h.dispatch("POST", "/api/teacher/reviews/batch", {}, _teacher(), {
        "operation_id": "OP-DECODE",
        "items": [{"claim_id": "CLM-DECODE", "verdict": "verified"}]})

    # %2D 是 '-' 的百分号编码
    st, body = h.dispatch("GET", "/api/teacher/reviews/CLM%2DDECODE",
                          {}, _teacher(), {})
    assert st == 200
    assert body["review"]["claim_id"] == "CLM-DECODE"


# ---------------------------------------------------------------------------
# 11. schema 一致性：create_all 与迁移同源
# ---------------------------------------------------------------------------
def test_table_exists_after_create_all(env):
    S, h, svc = env
    from sqlalchemy import inspect
    insp = inspect(S().get_bind())
    assert "task_review_records" in set(insp.get_table_names())
    cols = {c["name"] for c in insp.get_columns("task_review_records")}
    assert cols == {"id", "review_id", "operation_id", "batch_id", "claim_id",
                    "class_id", "task_version_id", "user_id", "verdict", "comment",
                    "reviewer_user_id", "reviewer_hash", "created_at"}


def test_migration_creates_same_table(tmp_path):
    """upgrade() 路径必须建出同一张表（与 create_all 同源）。"""
    from src.persistence import migrate as MIG

    url = "sqlite:///" + str(tmp_path / "mig_core.db").replace(os.sep, "/")
    MIG.upgrade("core", url)
    from sqlalchemy import create_engine, inspect
    eng = create_engine(url)
    try:
        insp = inspect(eng)
        assert "task_review_records" in set(insp.get_table_names())
        uniques = {tuple(sorted(u["column_names"]))
                   for u in insp.get_unique_constraints("task_review_records")}
        assert ("claim_id",) in uniques
        assert ("operation_id",) in uniques
        assert ("review_id",) in uniques
        idx = {i["name"] for i in insp.get_indexes("task_review_records")}
        assert {"ix_review_class", "ix_review_task", "ix_review_claim"} <= idx
    finally:
        eng.dispose()
    # downgrade 后表消失
    MIG.downgrade("core", url, "7e21d4a9c5f3")
    eng2 = create_engine(url)
    try:
        assert "task_review_records" not in set(inspect(eng2).get_table_names())
    finally:
        eng2.dispose()
