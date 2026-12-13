# -*- coding: utf-8 -*-
"""TA-32：草稿正式发布、进行中取消、补偿条件与批准回执绑定。

逐条钉住 TA-31 独立验收的四处缺陷：

  P1-1 真实草稿获批后仍无法发布（409）；
  P1-2 发布中途的取消被覆盖（方案被改回 published）；
  P1-3 补偿可释放仍有效的方案；遇到拒绝仍标完成；
  P2   省略决定 ID 时回执没有记录实际批准。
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
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, CreateTaskInput,
    PlanDecisionInput, PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import PublishedTaskRow, TeacherDecisionRow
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
                                       [C1], "TRC-TA32", "REQ-TA32")


@pytest.fixture()
def env(tmp_path):
    core_sf = make_session_factory(make_engine("sqlite:///" + str(tmp_path / "core.db")))
    init_db(make_engine("sqlite:///" + str(tmp_path / "core.db")), seed_synthetic_p01)
    bus_sf = biz_factory(biz_engine("sqlite:///" + str(tmp_path / "bus.db")))
    init_biz(biz_engine("sqlite:///" + str(tmp_path / "bus.db")), seed_business)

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


def _hold(date="2026-12-01", eq=None):
    return {"resource_id": eq or SYN_BUS["equipment_1"], "date": date,
            "start": "08:00", "end": "09:00"}


def _draft(env, title="草稿任务"):
    return env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title=title, goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-DRAFT-" + title)


def _plan_with(env, **rev_kw):
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], **rev_kw))
    return pid


# ---------------------------------------------------------------------------
# P1-1 草稿获批后必须能正式发布
# ---------------------------------------------------------------------------
def test_draft_approval_publishes_formally(env):
    """此前协调器把草稿交给只接受已发布任务的方法 -> 409。"""
    draft = _draft(env)
    pid = _plan_with(env, task_version_id=draft["task_version_id"])
    decision = env["plans"].decide(env["teacher"], pid,
                                   PlanDecisionInput(revision_no=1, decision="approve"))

    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=decision["decision_id"],
        operation_id="OP-DRAFT-PUB-1")
    assert out["status"] == RECEIPT_COMMITTED, out
    # 回执记录的是**正式**版本号，不再是草稿占位标识。
    assert out["published_task_version_id"]
    assert out["published_task_version_id"] != draft["task_version_id"]

    with env["core_sf"]() as s:
        row = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == out["published_task_version_id"])).scalars().first()
    assert row is not None and row.status == "published"
    view = env["lessons"].get_lesson(env["teacher"], env["lesson"]["lesson_id"])
    assert view["current_task_version_id"] == out["published_task_version_id"]


def test_draft_publish_retry_is_stable(env):
    draft = _draft(env, "草稿重试")
    pid = _plan_with(env, task_version_id=draft["task_version_id"])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    first = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-DRAFT-RETRY")
    again = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-DRAFT-RETRY")
    assert first["published_task_version_id"] == again["published_task_version_id"]


def test_draft_with_holds_publishes_both_domains(env):
    """带设备占用的草稿方案：两域都要读回，且预约真实存在。"""
    draft = _draft(env, "草稿带设备")
    pid = _plan_with(env, task_version_id=draft["task_version_id"],
                     resource_holds=[_hold()])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-DRAFT-HOLD")
    assert out["status"] == RECEIPT_COMMITTED, out
    assert out["booking_ids"] and out["published_task_version_id"]


# ---------------------------------------------------------------------------
# P1-2 进行中的取消不得被发布覆盖
# ---------------------------------------------------------------------------
def test_cancel_during_publish_wins(env):
    """业务预约已写、核心域未登记时取消：发布必须停下，方案不得变回 published。"""
    draft = _draft(env, "中途取消")
    pid = _plan_with(env, task_version_id=draft["task_version_id"],
                     resource_holds=[_hold("2026-12-02")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-MID-CANCEL", fault="after_booking")

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))

    with pytest.raises(ContractError) as exc:
        env["coord"].reconcile(env["teacher"], "OP-MID-CANCEL")
    assert exc.value.detail["reason_code"] == "plan_cancelled"

    view = env["plans"].get_plan(env["teacher"], pid)
    assert view["status"] == "cancelled"
    assert view["published"] is False
    with env["core_sf"]() as s:
        row = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == draft["task_version_id"])).scalars().first()
    assert row.status == "draft", "cancelled publish must not release the draft"
    rec = env["coord"].get_receipt(env["teacher"], "OP-MID-CANCEL")
    assert rec["booking_ids"]


# ---------------------------------------------------------------------------
# P1-3 补偿条件与逐笔结果
# ---------------------------------------------------------------------------
def test_cannot_compensate_an_effective_plan(env):
    """仍有效的方案不能被补偿掉预约。"""
    pid = _plan_with(env, resource_holds=[_hold("2026-12-03")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-CMP-EFFECTIVE")

    with pytest.raises(ContractError) as exc:
        env["coord"].compensate(env["teacher"], "OP-CMP-EFFECTIVE")
    assert exc.value.detail["reason_code"] == "plan_not_cancelled"

    with env["bus_sf"]() as s:
        rows = s.execute(select(BookingRow)).scalars().all()
    assert rows and rows[0].status == "pending", "effective plan must keep its hold"


def test_compensate_reports_refused_booking_and_stays_partial(env):
    """正在训练的预约无法取消：回执不得标成 compensated。"""
    pid = _plan_with(env, resource_holds=[_hold("2026-12-04")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    rec = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-CMP-INUSE")
    bid = rec["booking_ids"][0]

    booking_service = BookingService(env["bus_sf"])
    booking_service.approve_booking(env["teacher"], bid, "approved")
    booking_service.start_training(env["teacher"], {"booking_id": bid,
                                                    "operation_id": "OP-START-1"})

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    out = env["coord"].compensate(env["teacher"], "OP-CMP-INUSE")

    assert out["status"] == RECEIPT_PARTIAL, out["status"]
    assert out["failed_booking_ids"], "refused booking must be reported"
    assert out["failed_booking_ids"][0]["booking_id"] == bid
    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == bid)).scalars().first()
    assert row.status == "in_use"


def test_compensate_marks_completed_only_when_all_released(env):
    pid = _plan_with(env, resource_holds=[_hold("2026-12-05")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    rec = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-CMP-OK")
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    out = env["coord"].compensate(env["teacher"], "OP-CMP-OK")
    assert out["status"] == RECEIPT_COMPENSATED
    assert out["released_booking_ids"] == rec["booking_ids"]
    assert out["failed_booking_ids"] == []


# ---------------------------------------------------------------------------
# P2 回执必须记录服务端实际采用的批准
# ---------------------------------------------------------------------------
def test_omitted_decision_id_is_recorded_in_receipt(env):
    pid = _plan_with(env, resource_holds=[_hold("2026-12-06")])
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    # 调用方**不**传 decision_id。
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, operation_id="OP-NO-DECISION")
    assert out["status"] == RECEIPT_COMMITTED
    assert out["decision_id"] == d["decision_id"], \
        "receipt must persist the approval the server actually used"

    with env["core_sf"]() as s:
        row = s.execute(select(TeacherDecisionRow).where(
            TeacherDecisionRow.decision_id == d["decision_id"])).scalars().first()
    assert int(row.committed) == 1, "the used approval must be marked committed"
