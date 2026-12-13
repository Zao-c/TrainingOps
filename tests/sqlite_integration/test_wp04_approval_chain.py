# -*- coding: utf-8 -*-
"""WP04 批准链路：教师显式批准后，正式版本与预约才落地（走 WP03）。

钉住四条边界：
  1. 教师**拒绝**时零正式写入（无预约、无公开任务）；
  2. 教师**批准**时两域都落地，回执 committed；
  3. 越班教师批准被拒（FAIL_AUTHZ），且不产生任何写入；
  4. 协调层未装配时，批准只记录决定，不假装已发布。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, ResourceTreeService, init_db as init_biz,
    make_engine as biz_engine, make_session_factory as biz_factory, seed_business,
)
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, CreateTaskInput,
    PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import LessonTaskVersionRow
from src.persistence.seed import SYN, seed_synthetic_p01
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import PlanPublishCoordinator
from src.teaching.teacher_goal import DemoClock, TeacherGoalGraph

C1 = SYN["class_1"]
C2 = SYN["class_2"]
SYN_BUS_EQUIP = "EQ-SYN-BUS-001"


def _ctx(classes=None):
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       classes or [C1], "TRC-WP04B", "REQ-WP04B")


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
    tree = ResourceTreeService(bus_sf)
    coord = PlanPublishCoordinator(core_sf, tree, lessons, publish_service=publish)
    graph = TeacherGoalGraph(core_sf, tree, lessons,
                             clock=DemoClock(today="2026-11-27"),
                             coordinator=coord)
    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "lessons": lessons, "publish": publish,
            "tree": tree, "coord": coord, "graph": graph,
            "plans": PlanService(core_sf)}


def _make_plan_with_hold(env, date="2026-12-01"):
    draft = env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title="搬运训练", goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-WP04B-DRAFT")
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"],
        task_version_id=draft["task_version_id"],
        summary="机器人搬运训练",
        resource_holds=[{"resource_id": SYN_BUS_EQUIP, "date": date,
                         "start": "08:00", "end": "10:00"}]))
    return pid


def _bookings(env):
    with env["bus_sf"]() as s:
        return s.execute(select(BookingRow)).scalars().all()


def test_rejection_writes_nothing(env):
    pid = _make_plan_with_hold(env)
    before = len(_bookings(env))
    out = env["graph"].approve_and_publish(env["teacher"], pid, 1, decision="reject")
    assert out["outcome"] == "rejected"
    assert out["committed"] is False
    assert out["wrote_anything"] is False
    assert len(_bookings(env)) == before, "拒绝不得创建预约"
    with env["core_sf"]() as s:
        vers = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"],
            LessonTaskVersionRow.status == "published")).scalars().all()
    assert vers == [], "拒绝不得公开任务"


def test_approval_commits_both_domains(env):
    pid = _make_plan_with_hold(env)
    out = env["graph"].approve_and_publish(env["teacher"], pid, 1,
                                           decision="approve",
                                           operation_id="OP-WP04B-OK")
    assert out["outcome"] == "approved_and_committed", out
    assert out["committed"] is True
    assert len(_bookings(env)) == 1
    with env["core_sf"]() as s:
        vers = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"],
            LessonTaskVersionRow.status == "published")).scalars().all()
    assert len(vers) == 1


def test_cross_class_approval_is_rejected(env):
    pid = _make_plan_with_hold(env)
    outsider = _ctx([C2])     # 只有 C2 权限的教师
    before = len(_bookings(env))
    with pytest.raises(ContractError) as exc:
        env["graph"].approve_and_publish(outsider, pid, 1, decision="approve")
    assert exc.value.fail_code.value in ("FAIL_AUTHZ", "FAIL_NOT_FOUND")
    assert len(_bookings(env)) == before


def test_without_coordinator_approval_does_not_pretend(env):
    pid = _make_plan_with_hold(env)
    bare = TeacherGoalGraph(env["core_sf"], env["tree"], env["lessons"],
                            clock=DemoClock(today="2026-11-27"),
                            coordinator=None)
    out = bare.approve_and_publish(env["teacher"], pid, 1, decision="approve")
    assert out["committed"] is False
    assert out["outcome"] == "approved_but_not_published"
    assert len(_bookings(env)) == 0

