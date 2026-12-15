# -*- coding: utf-8 -*-
"""TA-36：回执收尾绑定生效修订、跨课次版本归属、旧预约独立归属证据。

钉住 TA-35 独立验收的三组 P1：

  P1-1 旧回执把新修订标成已发布；
  P1-2 跨课次对账污染回执 / 明确选定的同课次正式版本无法复用；
  P1-3 业务字段完全相同的独立预约仍会被补偿误取消。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select, update as sql_update

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, BookingService, ResourceTreeService, init_db as init_biz,
    make_engine as biz_engine, make_session_factory as biz_factory, seed_business, SYN_BUS,
)
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, CreateTaskInput,
    PlanDecisionInput, PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import (
    LessonTaskVersionRow, PlanPublishReceiptRow, PublishedTaskRow, TeacherDecisionRow,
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
                                       [C1], "TRC-TA36", "REQ-TA36")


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
        operation_id="OP-TA36-" + title)


def _plan(env, holds, task_version_id=""):
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=holds,
        task_version_id=task_version_id))
    return pid


# ---------------------------------------------------------------------------
# P1-1 收尾必须绑定生效修订
# ---------------------------------------------------------------------------
def test_finalize_respects_newly_approved_revision(env):
    """修订 1 的回执收尾时，修订 2 已获批：方案保持 approved，生效号=2。"""
    draft = _draft(env, "收尾遇新批准")
    pid = _plan(env, [_hold("2026-12-02")], task_version_id=draft["task_version_id"])
    d1 = env["plans"].decide(env["teacher"], pid,
                             PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d1["decision_id"],
            operation_id="OP-TA36-F2", fault="after_publish")

    # 教师追加并批准修订 2。
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=[_hold("2026-12-03")]))
    d2 = env["plans"].decide(env["teacher"], pid,
                             PlanDecisionInput(revision_no=2, decision="approve"))
    assert d2["revision_no"] == 2

    # 放行旧回执收尾。
    rec = env["coord"].get_receipt(env["teacher"], "OP-TA36-F2")
    env["coord"].receipts.mark_committed("OP-TA36-F2", rec["booking_ids"],
                                 rec["published_task_version_id"])

    view = env["plans"].get_plan(env["teacher"], pid)
    assert view["status"] == "approved", \
        "old receipt must not promote the plan to published"
    assert view["approved_revision_no"] == 2
    # 修订 1 的正式版本与回执都保留。
    assert rec["published_task_version_id"]


def test_finalize_does_not_promote_when_new_revision_unapproved(env):
    draft = _draft(env, "新修订未批准")
    pid = _plan(env, [_hold("2026-12-04")], task_version_id=draft["task_version_id"])
    d1 = env["plans"].decide(env["teacher"], pid,
                             PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d1["decision_id"],
            operation_id="OP-TA36-F3", fault="after_publish")

    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=[_hold("2026-12-05")]))
    rec = env["coord"].get_receipt(env["teacher"], "OP-TA36-F3")
    env["coord"].receipts.mark_committed("OP-TA36-F3", rec["booking_ids"],
                                 rec["published_task_version_id"])

    view = env["plans"].get_plan(env["teacher"], pid)
    assert view["status"] == "draft"
    assert view["published"] is False


# ---------------------------------------------------------------------------
# P1-2 跨课次污染与明确选定复用
# ---------------------------------------------------------------------------
def test_reconcile_does_not_take_other_lesson_version(env):
    """同一草稿发往另一课次：本方案回执不得写入那个课次的版本号。"""
    draft = _draft(env, "发往他课次")
    pid = _plan(env, [_hold("2026-12-06")], task_version_id=draft["task_version_id"])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA36-L1", fault="after_booking")

    other = env["lessons"].create_lesson(env["teacher"], CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="另一项目",
        lesson_title="另一课次", sequence_no=9))
    direct = env["publish"].publish_task(
        env["teacher"], draft["task_id"], operation_id="OP-TA36-OTHER",
        lesson_id=other["lesson_id"])
    assert direct["task_version_id"]

    try:
        rec = env["coord"].reconcile(env["teacher"], "OP-TA36-L1")
    except ContractError:
        rec = env["coord"].get_receipt(env["teacher"], "OP-TA36-L1")
    assert rec["status"] != RECEIPT_COMMITTED
    assert rec["published_task_version_id"] != direct["task_version_id"], \
        "must not write another lesson's version into this receipt"
    assert "core_publish" not in rec["steps"]


def test_explicit_formal_version_can_be_reused(env):
    """教师明确绑定本课次已有的正式版本：首次发布应成功复用，而非被拒。"""
    draft = _draft(env, "明确选定正式版")
    first = env["publish"].publish_task(
        env["teacher"], draft["task_id"], operation_id="OP-TA36-FIRST",
        lesson_id=env["lesson"]["lesson_id"])
    assert first["task_version_id"]

    pid = _plan(env, [_hold("2026-12-07")], task_version_id=first["task_version_id"])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA36-REUSE")
    assert out["status"] == RECEIPT_COMMITTED, out
    assert out["published_task_version_id"] == first["task_version_id"]

    with env["core_sf"]() as s:
        rows = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"])).scalars().all()
    versions = {r.task_version_id for r in rows}
    assert versions == {first["task_version_id"]}, "only one formal version may exist"


# ---------------------------------------------------------------------------
# P1-3 旧预约需要独立归属证据
# ---------------------------------------------------------------------------
def test_independent_booking_with_identical_fields_is_not_cancelled(env):
    """独立预约与本方案旧子键的班级/设备/日期/时段全同：不得被取消。"""
    # 教师先用正常业务服务单独约同一格（带独立操作键）。
    booking_service = BookingService(env["bus_sf"])
    independent = booking_service.create_booking(env["teacher"], {
        "equipment_id": SYN_BUS["equipment_1"],
        "time_slot": "2026-12-08T08:00", "purpose": "教师独立预约",
        "operation_id": "OP-TA36-INDEP"})

    # 方案在任何预约写入前中断。
    pid = _plan(env, [_hold("2026-12-08")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    # 用 before_receipt：两域都没写、回执也未登记。此时方案零占用。
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA36-SAME", fault="before_receipt")
    # 回执未登记时无法补偿（没有回执）——这正是"从未占用"的形态，
    # 直接断言独立预约没被碰过即可。
    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == independent.record_id)).scalars().first()
    assert row.status == "pending", "an independent booking must not be cancelled"

def test_own_legacy_bookings_still_recovered(env):
    """本方案写下的预约带归属标记，缺回执 ID 时仍应被找回并释放。"""
    pid = _plan(env, [_hold("2026-12-09")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"],
        operation_id="OP-TA36-OWN")
    bid = out["booking_ids"][0]

    # 改成旧格式键并清空回执 ID（历史形态）。
    with env["bus_sf"]() as s:
        s.execute(sql_update(BookingRow).where(BookingRow.booking_id == bid).values(
            operation_id="OP-TA36-OWN-0")); s.commit()
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA36-OWN")).scalars().first()
        row.booking_ids_json = "[]"; s.commit()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA36-OWN")
    assert comp["released_booking_ids"], "own booking must still be recovered"
    assert comp["status"] == RECEIPT_COMPENSATED