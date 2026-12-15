# -*- coding: utf-8 -*-
"""TA-29 / WP03-B：批准即发布的跨域协调与对账。

钉住 TASK.md WP03 要求的四条：

  1. 批准后两个域都**读回**才算成功——只有一边写入时报告 partial，不是成功；
  2. 丢响应（提交后抛错）不产生第二组写入，重试返回同一回执；
  3. 半成功（业务域已写、核心域未写）可对账收敛，不重复建预约；
  4. 预审 / 拒绝 / 取消仍然**零正式动作**：不建预约、不发布任务。

本文件用两个独立的 SQLite 文件（core / business）模拟真实的两库结构：
共享事务在这里**不存在**，这正是被测的约束。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, ResourceTreeService, init_db as init_biz, make_engine as biz_engine,
    make_session_factory as biz_factory, seed_business, SYN_BUS,
)
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, FailCode, PlanDecisionInput,
    PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import PlanPublishReceiptRow, PublishedTaskRow
from src.persistence.seed import SYN, seed_synthetic_p01
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import (
    PlanPublishCoordinator, RECEIPT_COMMITTED, RECEIPT_PARTIAL,
)

C1 = SYN["class_1"]


def ctx(user="U-SYN-T1", role=Role.TEACHER):
    return TrustedContext.from_session(user, role, SYN["tenant"], [C1],
                                       "TRC-TA29", "REQ-TA29")


@pytest.fixture()
def env(tmp_path):
    core_url = "sqlite:///" + str(tmp_path / "core.db")
    biz_url = "sqlite:///" + str(tmp_path / "bus.db")
    core_eng = make_engine(core_url)
    init_db(core_eng, seed_synthetic_p01)
    core_sf = make_session_factory(core_eng)

    bus_eng = biz_engine(biz_url)
    init_biz(bus_eng, seed_business)
    bus_sf = biz_factory(bus_eng)

    teacher = ctx()
    lessons = LessonService(core_sf)
    lesson = lessons.create_lesson(teacher, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))

    # 一条已发布的课次任务，供方案修订引用。
    with core_sf() as s:
        s.add(PublishedTaskRow(
            task_id="T-PLAN", task_version_id="TV-PLAN", published_task_id="PT-PLAN",
            class_id=C1, title="搬运训练", goal="完成搬运", steps_json="[]",
            status="published", version=1,
            created_at="2026-11-23T00:00:00+00:00"))
        s.commit()

    plans = PlanService(core_sf)
    biz = ResourceTreeService(bus_sf)
    coord = PlanPublishCoordinator(core_sf, biz, lessons)
    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "plans": plans, "biz": biz, "coord": coord,
            "lessons": lessons}


def _approved_plan(env, holds=None, task_version_id="", approve=True):
    plan = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"], title="搬运训练安排"))
    rev = env["plans"].append_revision(env["teacher"], plan["plan_id"],
                                       PlanRevisionInput(
                                           lesson_id=env["lesson"]["lesson_id"],
                                           summary="v1",
                                           task_version_id=task_version_id,
                                           resource_holds=holds or []))
    decision = None
    if approve:
        decision = env["plans"].decide(env["teacher"], plan["plan_id"],
                                       PlanDecisionInput(revision_no=1,
                                                         decision="approve"))
    return plan, rev, decision


def _hold(resource_id=None):
    return {"resource_id": resource_id or SYN_BUS["equipment_1"],
            "date": "2026-12-01", "start": "08:00", "end": "09:00"}


# ---------------------------------------------------------------------------
# 1. 两域都读回才算成功
# ---------------------------------------------------------------------------
def test_publish_commits_only_when_both_domains_read_back(env):
    plan, rev, decision = _approved_plan(env, holds=[_hold()])
    out = env["coord"].publish_approved_revision(
        env["teacher"], plan["plan_id"], 1,
        decision_id=decision["decision_id"], operation_id="OP-TEST-1")
    assert out["status"] == RECEIPT_COMMITTED
    assert out["booking_ids"], "business domain must be read back"

    # 业务域确实有这笔预约。
    with env["bus_sf"]() as s:
        rows = s.execute(select(BookingRow)).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "pending"


def test_plan_publishes_only_after_commit_not_at_approval(env):
    """审批本身不发布；发布是后续显式动作。"""
    plan, rev, decision = _approved_plan(env, holds=[_hold()])
    view = env["plans"].get_plan(env["teacher"], plan["plan_id"])
    assert view["status"] == "approved"
    assert view["published"] is False

    with env["bus_sf"]() as s:
        assert s.execute(select(BookingRow)).scalars().all() == []


# ---------------------------------------------------------------------------
# 2. 丢响应：不产生第二组写入
# ---------------------------------------------------------------------------
def test_lost_response_does_not_duplicate_writes(env):
    plan, rev, decision = _approved_plan(env, holds=[_hold()],
                                         task_version_id="TV-PLAN")
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], plan["plan_id"], 1,
            decision_id=decision["decision_id"],
            operation_id="OP-DUP-1", fault="after_publish")

    # 第一次已经把两边都写了，只是回执停在 partial。
    with env["bus_sf"]() as s:
        first = len(s.execute(select(BookingRow)).scalars().all())
    assert first == 1

    # 重试同一个 operation_id：把回执推向 committed，且不新增预约。
    out = env["coord"].publish_approved_revision(
        env["teacher"], plan["plan_id"], 1,
        decision_id=decision["decision_id"], operation_id="OP-DUP-1")
    assert out["status"] == RECEIPT_COMMITTED
    with env["bus_sf"]() as s:
        assert len(s.execute(select(BookingRow)).scalars().all()) == 1


# ---------------------------------------------------------------------------
# 3. 半成功：对账收敛，报 partial 而不是成功
# ---------------------------------------------------------------------------
def test_half_success_is_reported_as_partial_not_success(env):
    plan, rev, decision = _approved_plan(env, holds=[_hold()],
                                         task_version_id="TV-PLAN")
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], plan["plan_id"], 1,
            decision_id=decision["decision_id"],
            operation_id="OP-HALF-1", fault="after_booking")

    receipt = env["coord"].get_receipt(env["teacher"], "OP-HALF-1")
    assert receipt["status"] == RECEIPT_PARTIAL
    assert receipt["steps"] == ["business_booking"]
    assert receipt["booking_ids"]

    # 关键断言：**对账之前**回执如实报 partial，不谎报成功。
    # 随后对账补完剩余步骤，收敛为 committed，且不重复建预约。
    again = env["coord"].reconcile(env["teacher"], "OP-HALF-1")
    assert again["status"] == RECEIPT_COMMITTED
    with env["bus_sf"]() as s:
        assert len(s.execute(select(BookingRow)).scalars().all()) == 1


def test_reconcile_converges_without_duplicating_bookings(env):
    plan, rev, decision = _approved_plan(env, holds=[_hold()],
                                         task_version_id="TV-PLAN")
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], plan["plan_id"], 1,
            decision_id=decision["decision_id"],
            operation_id="OP-REC-1", fault="after_publish")

    out = env["coord"].reconcile(env["teacher"], "OP-REC-1")
    assert out["status"] == RECEIPT_COMMITTED
    with env["bus_sf"]() as s:
        assert len(s.execute(select(BookingRow)).scalars().all()) == 1


# ---------------------------------------------------------------------------
# 4. 预审 / 拒绝 / 取消：零正式动作
# ---------------------------------------------------------------------------
def test_non_approve_decisions_never_touch_either_domain(env):
    plan = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))
    env["plans"].append_revision(env["teacher"], plan["plan_id"],
                                 PlanRevisionInput(lesson_id=env["lesson"]["lesson_id"],
                                                   resource_holds=[_hold()]))
    for decision in ("preview", "reject", "cancel"):
        env["plans"].decide(env["teacher"], plan["plan_id"],
                            PlanDecisionInput(revision_no=1, decision=decision))

    # 没有任何回执、预约或发布。
    with env["core_sf"]() as s:
        assert s.execute(select(PlanPublishReceiptRow)).scalars().all() == []
    with env["bus_sf"]() as s:
        assert s.execute(select(BookingRow)).scalars().all() == []
    assert env["plans"].get_plan(env["teacher"], plan["plan_id"])["published"] is False


# ---------------------------------------------------------------------------
# 5. 只有已批准的修订可发布
# ---------------------------------------------------------------------------
def test_unapproved_revision_cannot_be_published(env):
    plan, rev, _decision = _approved_plan(env, holds=[_hold()], approve=False)
    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], plan["plan_id"], 1, operation_id="OP-NOT-APPROVED")
    assert exc.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert (exc.value.detail or {}).get("reason_code") == "revision_not_approved"


def test_business_refusal_marks_receipt_failed_and_writes_nothing(env):
    """业务域拒绝（资源不存在）时回执记 failed，且核心域不发布。"""
    plan, rev, decision = _approved_plan(env, holds=[_hold("EQ-DOES-NOT-EXIST")])
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], plan["plan_id"], 1,
            decision_id=decision["decision_id"], operation_id="OP-REFUSED")

    receipt = env["coord"].get_receipt(env["teacher"], "OP-REFUSED")
    assert receipt["status"] == "failed"
    with env["bus_sf"]() as s:
        assert s.execute(select(BookingRow)).scalars().all() == []
    assert env["plans"].get_plan(env["teacher"], plan["plan_id"])["published"] is False


@pytest.mark.parametrize("role, class_id", [
    (Role.STUDENT, C1),
    (Role.TEACHER, SYN["class_2"]),
])
def test_receipt_operations_require_teacher_scope(env, role, class_id):
    plan, _, decision = _approved_plan(env, holds=[_hold()], task_version_id="TV-PLAN")
    coordinator = env["coord"]
    operation_id = "OP-RECEIPT-SCOPE"
    with pytest.raises(ContractError):
        coordinator.publish_approved_revision(
            env["teacher"], plan["plan_id"], 1,
            decision_id=decision["decision_id"], operation_id=operation_id,
            fault="after_booking")

    before = coordinator.get_receipt(env["teacher"], operation_id)
    assert before["status"] == "partial"
    other = TrustedContext.from_session(
        "U-OTHER", role, SYN["tenant"], [class_id], "TRC-OTHER", "REQ-OTHER")

    for operation, target in (
        (coordinator.get_receipt, operation_id),
        (coordinator.list_receipts, plan["plan_id"]),
        (coordinator.reconcile, operation_id),
        (coordinator.compensate, operation_id),
    ):
        with pytest.raises(ContractError) as exc:
            operation(other, target)
        assert exc.value.fail_code.value == "FAIL_AUTHZ"

    assert coordinator.get_receipt(env["teacher"], operation_id) == before
    with env["bus_sf"]() as session:
        bookings = session.execute(select(BookingRow)).scalars().all()
        assert len(bookings) == 1
        assert bookings[0].status == "pending"

    result = coordinator.reconcile(env["teacher"], operation_id)
    assert result["status"] == RECEIPT_COMMITTED


@pytest.mark.parametrize("fault", [None, "after_booking"], ids=["committed", "partial"])
def test_receipt_registration_rechecks_target_after_stale_lookup(env, monkeypatch, fault):
    coordinator = env["coord"]
    first, _, first_decision = _approved_plan(env, holds=[_hold()])
    second, _, second_decision = _approved_plan(env, holds=[_hold()])
    operation_id = "OP-RECEIPT-RACE"

    def publish_first():
        return coordinator.publish_approved_revision(
            env["teacher"], first["plan_id"], 1,
            decision_id=first_decision["decision_id"],
            operation_id=operation_id, fault=fault)

    # A competing request commits after this request's initial lookup.
    original_find = coordinator.receipts.find

    def interleaved_find(op):
        assert original_find(op) is None
        with monkeypatch.context() as nested:
            nested.setattr(coordinator.receipts, "find", original_find)
            if fault:
                with pytest.raises(ContractError) as exc:
                    publish_first()
                assert exc.value.fail_code is FailCode.FAIL_DB
            else:
                assert publish_first()["status"] == RECEIPT_COMMITTED
        return None

    with monkeypatch.context() as patch:
        patch.setattr(coordinator.receipts, "find", interleaved_find)
        with pytest.raises(ContractError) as exc:
            coordinator.publish_approved_revision(
                env["teacher"], second["plan_id"], 1,
                decision_id=second_decision["decision_id"],
                operation_id=operation_id)

    assert exc.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert exc.value.detail["reason_code"] == "operation_id_target_mismatch"
    assert exc.value.detail["mismatch"] == "plan_mismatch"
    receipt = coordinator.get_receipt(env["teacher"], operation_id)
    assert receipt["plan_id"] == first["plan_id"]
    assert receipt["decision_id"] == first_decision["decision_id"]
    assert receipt["status"] == (RECEIPT_PARTIAL if fault else RECEIPT_COMMITTED)
    assert env["plans"].get_plan(env["teacher"], second["plan_id"])["status"] == "approved"
    with env["bus_sf"]() as session:
        rows = session.execute(select(BookingRow)).scalars().all()
        assert [row.booking_id for row in rows] == receipt["booking_ids"]
    with env["core_sf"]() as session:
        assert len(session.execute(select(PlanPublishReceiptRow)).scalars().all()) == 1
