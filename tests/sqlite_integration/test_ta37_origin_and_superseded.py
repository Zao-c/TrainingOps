# -*- coding: utf-8 -*-
"""TA-37：预约归属改为服务端登记；旧版被取代后的回执恢复与补偿读回。

钉住 TA-36 独立验收的两组 P1：

  P1-1 补偿依据请求可控的值判定归属，会误取消独立预约；
  P1-2 核心正式版本已提交但回执不完整时误报未完成 / 漏报保留版本。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, BookingService, ResourceTreeService, init_db as init_biz,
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
                                       [C1], "TRC-TA37", "REQ-TA37")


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


def _draft(env, title):
    return env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title=title, goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-TA37-" + title)


def _plan(env, holds, task_version_id=""):
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=holds,
        task_version_id=task_version_id))
    return pid


# ---------------------------------------------------------------------------
# P1-1 归属只认服务端登记
# ---------------------------------------------------------------------------
def test_student_booking_is_not_cancelled_by_plan_compensation(env):
    """学生先约工位；教师发布同段方案遭冲突；取消方案补偿不得动学生的预约。"""
    # 学生用自己的身份创建独立预约（普通业务入口）。
    student = TrustedContext.from_session("U-SYN-A", Role.STUDENT, SYN["tenant"],
                                          [C1], "TRC-STU", "REQ-STU")
    indep = BookingService(env["bus_sf"]).create_booking(student, {
        "equipment_id": SYN_BUS["equipment_1"],
        "time_slot": "2026-12-10T08:00", "purpose": "学生练习",
        "operation_id": "OP-STUDENT-1"})

    pid = _plan(env, [_hold("2026-12-10")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    # 发布应当因资源冲突被拒。
    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA37-CONFLICT")
    assert exc.value.detail["reason_code"] == "resource_conflict"

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA37-CONFLICT")

    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == indep.record_id)).scalars().first()
    assert row.status == "pending", "student's independent booking must not be cancelled"
    assert indep.record_id not in comp["released_booking_ids"]


def test_purpose_spoofing_cannot_create_ownership(env):
    """普通预约在 purpose 里写上一模一样的文字，也不能被当成本方案的占用。"""
    student = TrustedContext.from_session("U-SYN-A", Role.STUDENT, SYN["tenant"],
                                          [C1], "TRC-STU2", "REQ-STU2")
    booked = BookingService(env["bus_sf"]).create_booking(student, {
        "equipment_id": SYN_BUS["equipment_1"],
        "time_slot": "2026-12-11T08:00",
        # 伪造协调层的归属标记文本
        "purpose": "[plan-publish] 伪造",
        "operation_id": "OP-TA37-SPOOF#0"})
    with env["bus_sf"]() as s:
        assert s.execute(select(BookingOriginRow).where(
            BookingOriginRow.booking_id == booked.record_id)).scalars().first() is None

    with env["bus_sf"]() as s:
        assert s.execute(select(BookingOriginRow).where(
            BookingOriginRow.operation_id == "OP-TA37-SPOOF"
        )).scalars().all() == []


def test_own_bookings_still_released_via_origin(env):
    """本方案创建的预约有归属登记，补偿时正常释放。"""
    pid = _plan(env, [_hold("2026-12-12")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA37-OWN")

    with env["bus_sf"]() as s:
        origin = s.execute(select(BookingOriginRow).where(
            BookingOriginRow.booking_id == out["booking_ids"][0])).scalars().first()
    assert origin is not None and origin.operation_id == "OP-TA37-OWN"

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA37-OWN")
    assert comp["status"] == RECEIPT_COMPENSATED
    assert comp["released_booking_ids"] == out["booking_ids"]


# ---------------------------------------------------------------------------
# P1-2 旧版被取代后的恢复 / 补偿读回
# ---------------------------------------------------------------------------
def test_reconcile_recovers_superseded_version(env):
    """旧版本被新版取代后，旧回执仍应能补全并进入 committed。"""
    draft = _draft(env, "旧版取代")
    pid = _plan(env, [_hold("2026-12-13")], task_version_id=draft["task_version_id"])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA37-SUP", fault="after_publish")

    # 清掉步骤与版本号，模拟"核心已提交、回执未写"。
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA37-SUP")).scalars().first()
        row.steps_json = "[]"
        row.published_task_version_id = ""
        s.commit()
        real = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"])).scalars().first()

    rebuilt = PlanPublishCoordinator(env["core_sf"],
                                     ResourceTreeService(env["bus_sf"]),
                                     env["lessons"], publish_service=env["publish"])
    out = rebuilt.reconcile(env["teacher"], "OP-TA37-SUP")
    assert out["status"] == RECEIPT_COMMITTED, out
    assert out["published_task_version_id"] == real.task_version_id


def test_compensate_reports_kept_formal_version(env):
    """核心已提交但回执未记录时，取消补偿必须如实报出保留的正式版本。"""
    draft = _draft(env, "补偿读回")
    pid = _plan(env, [_hold("2026-12-14")], task_version_id=draft["task_version_id"])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA37-KEEP", fault="after_publish")

    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA37-KEEP")).scalars().first()
        row.steps_json = "[]"
        row.published_task_version_id = ""
        s.commit()
        real = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"])).scalars().first()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA37-KEEP")

    assert comp["kept_lesson_revision"] is True, \
        "compensation must report the kept formal version"
    assert comp["kept_task_version_id"] == real.task_version_id, comp
