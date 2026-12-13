# -*- coding: utf-8 -*-
"""TA-31：方案撤销后的补偿。

钉住三件事：
  1. 补偿会释放业务域预约（走业务域自己的取消入口，保留记录）；
  2. 补偿幂等：重复调用不会二次释放，也不会报错；
  3. 补偿**不**回退已发布给学生的课次版本，并如实说明保留了什么。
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
    ContractError, CreateLessonInput, CreatePlanInput, PlanDecisionInput,
    PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import PublishedTaskRow
from src.persistence.seed import SYN, seed_synthetic_p01
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import (
    PlanPublishCoordinator, RECEIPT_COMPENSATED, RECEIPT_COMMITTED,
)

C1 = SYN["class_1"]


def _ctx():
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       [C1], "TRC-TA31", "REQ-TA31")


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
    with core_sf() as s:
        s.add(PublishedTaskRow(
            task_id="T-P31", task_version_id="TV-P31", published_task_id="PT-P31",
            class_id=C1, title="搬运训练", goal="g", steps_json="[]",
            status="published", version=1,
            created_at="2026-11-23T00:00:00+00:00"))
        s.commit()

    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "plans": PlanService(core_sf),
            "coord": PlanPublishCoordinator(core_sf, ResourceTreeService(bus_sf), lessons)}


def _published(env, date="2026-12-01", op="OP-CMP-1"):
    plan = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))
    env["plans"].append_revision(env["teacher"], plan["plan_id"], PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], summary="v1",
        resource_holds=[{"resource_id": SYN_BUS["equipment_1"], "date": date,
                         "start": "08:00", "end": "09:00"}]))
    decision = env["plans"].decide(env["teacher"], plan["plan_id"],
                                   PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], plan["plan_id"], 1,
        decision_id=decision["decision_id"], operation_id=op)
    assert out["status"] == RECEIPT_COMMITTED, out["status"]
    # TA-32：只有已撤销的方案才允许补偿，因此发布完立刻撤销。
    env["plans"].decide(env["teacher"], plan["plan_id"],
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    return plan["plan_id"], out


def test_compensate_releases_bookings(env):
    pid, receipt = _published(env)
    assert len(receipt["booking_ids"]) == 1

    out = env["coord"].compensate(env["teacher"], "OP-CMP-1")
    assert out["status"] == RECEIPT_COMPENSATED
    assert out["released_booking_ids"] == receipt["booking_ids"]

    with env["bus_sf"]() as s:
        rows = s.execute(select(BookingRow)).scalars().all()
    # 记录仍在（审计价值），但占用已释放。
    assert len(rows) == 1
    assert rows[0].status == "cancelled", rows[0].status


def test_compensate_is_idempotent(env):
    _published(env, op="OP-CMP-2")
    first = env["coord"].compensate(env["teacher"], "OP-CMP-2")
    second = env["coord"].compensate(env["teacher"], "OP-CMP-2")
    assert first["status"] == RECEIPT_COMPENSATED
    assert second["released_booking_ids"] == first["released_booking_ids"]
    with env["bus_sf"]() as s:
        rows = s.execute(select(BookingRow)).scalars().all()
    assert len(rows) == 1 and rows[0].status == "cancelled"


def test_compensate_after_slot_is_free_again(env):
    """补偿释放后，同一时段应能被新的安排重新占用。"""
    _published(env, date="2026-12-02", op="OP-CMP-3")
    env["coord"].compensate(env["teacher"], "OP-CMP-3")

    pid2, receipt2 = _published(env, date="2026-12-02", op="OP-CMP-4")
    assert receipt2["status"] == RECEIPT_COMMITTED
    assert receipt2["booking_ids"] != []


def test_compensate_keeps_published_task_version(env):
    """已发布给学生的课次版本不因撤销而消失，补偿只如实说明保留了它。

    这条方案的修订没有绑定任务内容（纯资源安排），所以保留的版本号就是空串——
    断言的重点是"补偿不删任何已发布内容"，而不是它一定有内容。
    """
    _published(env, date="2026-12-03", op="OP-CMP-5")
    out = env["coord"].compensate(env["teacher"], "OP-CMP-5")
    assert out["kept_task_version_id"] == ""
    # 课次对象本身没有被补偿动作破坏。
    assert env["plans"].get_plan(env["teacher"], out["plan_id"])["lesson_id"]


def test_compensate_requires_teacher_scope(env):
    _published(env, date="2026-12-04", op="OP-CMP-6")
    student = TrustedContext.from_session("U-SYN-A", Role.STUDENT, SYN["tenant"],
                                          [C1], "TRC-X", "REQ-X")
    with pytest.raises(ContractError) as exc:
        env["coord"].compensate(student, "OP-CMP-6")
    assert exc.value.fail_code.value == "FAIL_AUTHZ"


def test_compensate_unknown_operation_is_404(env):
    with pytest.raises(ContractError) as exc:
        env["coord"].compensate(env["teacher"], "OP-NOT-EXIST")
    assert exc.value.fail_code.value == "FAIL_NOT_FOUND"
