# -*- coding: utf-8 -*-
"""TA-39：归属证据不足时不得报 committed；补偿重试保留待核查 ID。

钉住 TA-38 独立验收的两组问题：

  P1 两笔占用只核实到一笔，对账仍报成功；发布重试在归属为空时仍报成功。
  P2 首次补偿列出的待核查 ID，第二次补偿时丢失。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select, delete as sql_delete

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, ResourceTreeService, init_db as init_biz,
    make_engine as biz_engine, make_session_factory as biz_factory, seed_business, SYN_BUS,
)
from src.business.models import BookingOriginRow
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, CreateTaskInput,
    PlanDecisionInput, PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import (
    LessonTaskVersionRow, PlanPublishReceiptRow, PublishedTaskRow,
)
from src.persistence.seed import SYN, seed_synthetic_p01
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import (
    PlanPublishCoordinator, RECEIPT_COMMITTED, RECEIPT_COMPENSATED, RECEIPT_PARTIAL,
)

C1 = SYN["class_1"]


def _ctx():
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       [C1], "TRC-TA39", "REQ-TA39")


@pytest.fixture()
def env(tmp_path):
    core_url = "sqlite:///" + str(tmp_path / "core.db")
    bus_url = "sqlite:///" + str(tmp_path / "bus.db")
    core_sf = make_session_factory(make_engine(core_url))
    init_db(make_engine(core_url), seed_synthetic_p01)
    bus_sf = biz_factory(biz_engine(bus_url))
    init_biz(biz_engine(bus_url), seed_business)

    teacher = _ctx()
    lessons = LessonService(core_sf)
    lesson = lessons.create_lesson(teacher, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))
    publish = PublishService(core_sf)
    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "lessons": lessons, "publish": publish,
            "plans": PlanService(core_sf),
            "coord": PlanPublishCoordinator(core_sf, ResourceTreeService(bus_sf),
                                            lessons, publish_service=publish)}


def _hold(date, start="08:00", end="09:00"):
    return {"resource_id": SYN_BUS["equipment_1"], "date": date,
            "start": start, "end": end}


def _plan(env, holds, task_version_id=""):
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=holds,
        task_version_id=task_version_id))
    return pid


def _draft(env, title):
    return env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title=title, goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-TA39-" + title)


# ---------------------------------------------------------------------------
# P1 归属证据不足 -> 不得 committed
# ---------------------------------------------------------------------------
def test_reconcile_requires_every_hold_verified(env):
    """两笔占用只核实到一笔：对账必须停在 partial 并报告缺失项。"""
    pid = _plan(env, [_hold("2026-12-01"), _hold("2026-12-01", "10:00", "11:00")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA39-PART", fault="after_booking")

    # 抹掉第二笔的归属登记（模拟升级前的存量状态）。
    with env["bus_sf"]() as s:
        origins = s.execute(select(BookingOriginRow).where(
            BookingOriginRow.operation_id == "OP-TA39-PART")).scalars().all()
        second = [o for o in origins if int(o.hold_index) == 1][0]
        s.execute(sql_delete(BookingOriginRow).where(
            BookingOriginRow.booking_id == second.booking_id))
        s.commit()

    rebuilt = PlanPublishCoordinator(env["core_sf"],
                                     ResourceTreeService(env["bus_sf"]),
                                     env["lessons"], publish_service=env["publish"])
    out = rebuilt.reconcile(env["teacher"], "OP-TA39-PART")
    assert out["status"] == RECEIPT_PARTIAL, out
    assert out["status"] != RECEIPT_COMMITTED


def test_publish_retry_requires_verified_ownership(env):
    """既有预约没有归属登记：重试发布不得报 committed。"""
    pid = _plan(env, [_hold("2026-12-02")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA39-RETRY", fault="after_booking")

    # 抹掉归属并清空回执步骤：业务预约仍在库里。
    with env["bus_sf"]() as s:
        s.execute(sql_delete(BookingOriginRow).where(
            BookingOriginRow.operation_id == "OP-TA39-RETRY"))
        s.commit()
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA39-RETRY")).scalars().first()
        row.steps_json = "[]"
        row.booking_ids_json = "[]"
        s.commit()

    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA39-RETRY")
    assert exc.value.detail["reason_code"] == "booking_ownership_unverified"
    rec = env["coord"].get_receipt(env["teacher"], "OP-TA39-RETRY")
    assert rec["status"] != RECEIPT_COMMITTED


def test_all_holds_verified_still_commits(env):
    """全部占用都能核实：正常提交（不能因为收紧而误伤）。"""
    pid = _plan(env, [_hold("2026-12-03"), _hold("2026-12-03", "10:00", "11:00")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA39-OK")
    assert out["status"] == RECEIPT_COMMITTED, out
    assert len(out["booking_ids"]) == 2


# ---------------------------------------------------------------------------
# P2 补偿重试保留待核查 ID
# ---------------------------------------------------------------------------
def test_compensation_retry_keeps_unverified_ids(env):
    """首次补偿列出的待核查 ID，第二次补偿仍必须列出。"""
    pid = _plan(env, [_hold("2026-12-04"), _hold("2026-12-04", "10:00", "11:00")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA39-CMP")
    ids = out["booking_ids"]
    assert len(ids) == 2

    # 抹掉第二笔的归属：它将成为"待核查"。
    with env["bus_sf"]() as s:
        origins = s.execute(select(BookingOriginRow).where(
            BookingOriginRow.operation_id == "OP-TA39-CMP")).scalars().all()
        second = [o for o in origins if int(o.hold_index) == 1][0]
        unverified_bid = second.booking_id
        s.execute(sql_delete(BookingOriginRow).where(
            BookingOriginRow.booking_id == unverified_bid))
        s.commit()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))

    first = env["coord"].compensate(env["teacher"], "OP-TA39-CMP")
    assert first["status"] == RECEIPT_PARTIAL
    assert unverified_bid in first["unverified_booking_ids"]

    second = env["coord"].compensate(env["teacher"], "OP-TA39-CMP")
    assert second["status"] == RECEIPT_PARTIAL
    assert unverified_bid in second["unverified_booking_ids"], \
        "unverified ids must survive a compensation retry"

    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == unverified_bid)).scalars().first()
    assert row.status == "pending", "unverified booking must stay pending"


def test_compensation_retry_is_still_idempotent(env):
    """全部可核实时，重复补偿保持幂等且不重复释放。"""
    pid = _plan(env, [_hold("2026-12-05")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA39-IDEM")
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    first = env["coord"].compensate(env["teacher"], "OP-TA39-IDEM")
    second = env["coord"].compensate(env["teacher"], "OP-TA39-IDEM")
    assert first["status"] == RECEIPT_COMPENSATED
    assert second["released_booking_ids"] == first["released_booking_ids"]
    assert second["unverified_booking_ids"] == []
