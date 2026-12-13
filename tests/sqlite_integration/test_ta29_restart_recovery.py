# -*- coding: utf-8 -*-
"""TA-29 / WP03-B：重启恢复与半成功收敛。

为什么单独一个文件：重启恢复的正确性不能靠"换个 session 再读一遍"证明。
这里用**两个独立的 SQLite 文件库**，先制造一个真实的中间态（业务域已写、
核心域未写），然后**丢弃全部会话工厂与协调器实例**，用全新的实例（模拟
进程重启）从回执表恢复。

要证明的三件事：
  1. 重启后回执仍然存在且状态如实（不会"重启即成功"）；
  2. 重启后对账只补未完成的步骤，不重复建预约；
  3. 已经 committed 的回执在重启后重放不会产生第二组写入。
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
    PlanPublishCoordinator, RECEIPT_COMMITTED, RECEIPT_PARTIAL,
)

C1 = SYN["class_1"]


def _ctx():
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       [C1], "TRC-TA29R", "REQ-TA29R")


class World:
    """一个"进程"：拥有自己的会话工厂与协调器。重建它 = 模拟重启。"""

    def __init__(self, core_url, biz_url, initWithSeed):
        core_eng = make_engine(core_url)
        if initWithSeed:
            init_db(core_eng, seed_synthetic_p01)
        self.core_sf = make_session_factory(core_eng)

        bus_eng = biz_engine(biz_url)
        if initWithSeed:
            init_biz(bus_eng, seed_business)
        self.bus_sf = biz_factory(bus_eng)

        self.teacher = _ctx()
        self.lessons = LessonService(self.core_sf)
        self.plans = PlanService(self.core_sf)
        self.biz = ResourceTreeService(self.bus_sf)
        self.coord = PlanPublishCoordinator(self.core_sf, self.biz, self.lessons)


@pytest.fixture()
def urls(tmp_path):
    return ("sqlite:///" + str(tmp_path / "core.db"),
            "sqlite:///" + str(tmp_path / "bus.db"))


def _prepare(world):
    lesson = world.lessons.create_lesson(world.teacher, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))
    with world.core_sf() as s:
        s.add(PublishedTaskRow(
            task_id="T-PLAN", task_version_id="TV-PLAN", published_task_id="PT-PLAN",
            class_id=C1, title="搬运训练", goal="完成搬运", steps_json="[]",
            status="published", version=1,
            created_at="2026-11-23T00:00:00+00:00"))
        s.commit()
    plan = world.plans.create_plan(world.teacher, CreatePlanInput(
        lesson_id=lesson["lesson_id"]))
    world.plans.append_revision(world.teacher, plan["plan_id"], PlanRevisionInput(
        lesson_id=lesson["lesson_id"], summary="v1", task_version_id="TV-PLAN",
        resource_holds=[{"resource_id": SYN_BUS["equipment_1"], "date": "2026-12-01",
                         "start": "08:00", "end": "09:00"}]))
    decision = world.plans.decide(world.teacher, plan["plan_id"],
                                  PlanDecisionInput(revision_no=1, decision="approve"))
    return plan["plan_id"], decision["decision_id"]


def test_partial_receipt_survives_restart_and_is_honest(urls):
    core_url, biz_url = urls
    w1 = World(core_url, biz_url, True)
    pid, did = _prepare(w1)

    with pytest.raises(ContractError):
        w1.coord.publish_approved_revision(w1.teacher, pid, 1, decision_id=did,
                                           operation_id="OP-RESTART-1",
                                           fault="after_booking")

    # ---- 模拟重启：丢弃全部实例，只用两个 URL 重建 ----
    w2 = World(core_url, biz_url, False)
    receipt = w2.coord.get_receipt(w2.teacher, "OP-RESTART-1")
    # 重启不会把半成功"洗白"成成功。
    assert receipt["status"] == RECEIPT_PARTIAL
    assert receipt["steps"] == ["business_booking"]

    # 对账继续走完剩余步骤：补核心域发布，不重复建预约。
    out = w2.coord.reconcile(w2.teacher, "OP-RESTART-1")
    assert out["status"] == RECEIPT_COMMITTED
    with w2.bus_sf() as s:
        assert len(s.execute(select(BookingRow)).scalars().all()) == 1, \
            "recovery must not create a second booking"


def test_committed_receipt_is_idempotent_across_restart(urls):
    core_url, biz_url = urls
    w1 = World(core_url, biz_url, True)
    pid, did = _prepare(w1)
    first = w1.coord.publish_approved_revision(w1.teacher, pid, 1, decision_id=did,
                                               operation_id="OP-RESTART-2")
    assert first["status"] == RECEIPT_COMMITTED

    w2 = World(core_url, biz_url, False)
    again = w2.coord.publish_approved_revision(w2.teacher, pid, 1, decision_id=did,
                                               operation_id="OP-RESTART-2")
    assert again["status"] == RECEIPT_COMMITTED
    assert again["booking_ids"] == first["booking_ids"]
    with w2.bus_sf() as s:
        assert len(s.execute(select(BookingRow)).scalars().all()) == 1
