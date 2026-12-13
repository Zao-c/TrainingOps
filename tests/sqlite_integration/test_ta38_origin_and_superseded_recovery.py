# -*- coding: utf-8 -*-
"""TA-38：补偿只认归属登记；旧版被取代后回执仍可恢复。

钉住 TA-37 独立验收的两处 P1：

  P1-1 补偿预载回执里的预约 ID，历史预约在"回执有 ID"时仍被取消；
       预约创建与归属登记分两次提交，登记失败被吞掉。
  P1-2 恢复查询只搜 status='published'，旧版被取代后卡在 partial。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select, delete as sql_delete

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
                                       [C1], "TRC-TA38", "REQ-TA38")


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
        operation_id="OP-TA38-" + title)


# ---------------------------------------------------------------------------
# P1-1 补偿只认归属登记
# ---------------------------------------------------------------------------
def test_historical_booking_kept_when_receipt_still_has_id(env):
    """回执仍存着预约 ID，但那笔预约没有归属登记 -> 必须保留。"""
    pid = _plan(env, [_hold("2026-12-01")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA38-OLDID")
    bid = out["booking_ids"][0]

    # 模拟"升级前的历史状态"：删掉归属登记，回执仍留着 ID。
    with env["bus_sf"]() as s:
        s.execute(sql_delete(BookingOriginRow).where(
            BookingOriginRow.booking_id == bid))
        s.commit()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA38-OLDID")

    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == bid)).scalars().first()
    assert row.status == "pending", "unverified booking must be kept"
    assert bid not in comp["released_booking_ids"]
    assert comp["status"] == RECEIPT_PARTIAL
    assert bid in comp.get("unverified_booking_ids", [])


def test_booking_and_origin_are_same_transaction(env):
    """归属登记与预约同事务：预约存在就必然有归属。"""
    pid = _plan(env, [_hold("2026-12-02"), _hold("2026-12-02", "10:00", "11:00")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA38-SAME")
    assert len(out["booking_ids"]) == 2

    with env["bus_sf"]() as s:
        origins = s.execute(select(BookingOriginRow).where(
            BookingOriginRow.operation_id == "OP-TA38-SAME")).scalars().all()
    assert len(origins) == 2, "every booking must have an origin row"
    assert {o.booking_id for o in origins} == set(out["booking_ids"])
    assert {o.hold_index for o in origins} == {0, 1}


def test_verified_bookings_are_released(env):
    """有归属登记的本方案预约，补偿时正常释放。"""
    pid = _plan(env, [_hold("2026-12-03")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA38-OK")
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA38-OK")
    assert comp["status"] == RECEIPT_COMPENSATED
    assert comp["released_booking_ids"] == out["booking_ids"]


# ---------------------------------------------------------------------------
# P1-2 旧版被取代后的恢复
# ---------------------------------------------------------------------------
def test_reconcile_recovers_version_after_supersede(env):
    """第一次发布已提交、回执只记步骤；发布下一版后旧版 superseded，仍能恢复。"""
    draft = _draft(env, "取代恢复")
    pid = _plan(env, [_hold("2026-12-04")], task_version_id=draft["task_version_id"])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA38-SUP", fault="after_publish")

    # 回执只记步骤、不记版本号（真实中断形态）。
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA38-SUP")).scalars().first()
        row.published_task_version_id = ""
        s.commit()
        old_tv = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"])).scalars().first()
        old_tv_id = old_tv.task_version_id

    # 教师正常发布**下一版**：旧版被置为 superseded。
    second = _draft(env, "取代恢复-v2")
    env["publish"].publish_task(env["teacher"], second["task_id"],
                                operation_id="OP-TA38-NEXT",
                                lesson_id=env["lesson"]["lesson_id"])
    with env["core_sf"]() as s:
        old_row = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.task_version_id == old_tv_id)).scalars().first()
    assert old_row.status == "superseded", old_row.status

    # 恢复旧回执：必须收敛，并指向**旧版本**（不是新的那一版）。
    rebuilt = PlanPublishCoordinator(env["core_sf"],
                                     ResourceTreeService(env["bus_sf"]),
                                     env["lessons"], publish_service=env["publish"])
    out = rebuilt.reconcile(env["teacher"], "OP-TA38-SUP")
    assert out["status"] == RECEIPT_COMMITTED, out
    assert out["published_task_version_id"] == old_tv_id, out

    # 当前生效版本仍是新的那一版。
    view = env["lessons"].get_lesson(env["teacher"], env["lesson"]["lesson_id"])
    assert view["current_task_version_id"] != old_tv_id


def test_compensation_reports_superseded_kept_version(env):
    """核心版本已被新版取代时，补偿仍应报出保留的是那一个版本。"""
    draft = _draft(env, "取代补偿")
    pid = _plan(env, [_hold("2026-12-05")], task_version_id=draft["task_version_id"])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA38-KEEP", fault="after_publish")

    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA38-KEEP")).scalars().first()
        row.steps_json = "[]"
        row.published_task_version_id = ""
        s.commit()
        old_tv_id = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"])
        ).scalars().first().task_version_id

    second = _draft(env, "取代补偿-v2")
    env["publish"].publish_task(env["teacher"], second["task_id"],
                                operation_id="OP-TA38-NEXT2",
                                lesson_id=env["lesson"]["lesson_id"])

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA38-KEEP")
    assert comp["kept_lesson_revision"] is True, comp
    assert comp["kept_task_version_id"] == old_tv_id, comp
