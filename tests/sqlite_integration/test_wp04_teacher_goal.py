# -*- coding: utf-8 -*-
"""WP04：教师目标图（澄清 -> 只读查证 -> 提案 -> 显式批准）的最小回归。

钉住四件事：
  1. 相对日期解析**可重复**（固定演示时钟），解析不了就返回 None 而不是猜；
  2. 有歧义时返回澄清问题，`needs_clarification=True`；
  3. 只读查证**不写任何业务表**（提案前后预约行数不变）；
  4. 冲突时给出有限条可解释替代，且替代仍不写库。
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
    SYN_BUS,
)
from src.contracts import CreateLessonInput, TrustedContext
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.seed import SYN, seed_synthetic_p01
from src.teaching.lesson import LessonService
from src.teaching.teacher_goal import (
    DemoClock, TeacherGoalGraph, resolve_relative_date,
)

C1 = SYN["class_1"]


def _ctx():
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       [C1], "TRC-WP04", "REQ-WP04")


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
    tree = ResourceTreeService(bus_sf)
    clock = DemoClock(today="2026-11-27")   # 周五
    graph = TeacherGoalGraph(core_sf, tree, lessons, clock=clock)
    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "tree": tree, "graph": graph, "clock": clock}


def _bookings(env):
    with env["bus_sf"]() as s:
        return s.execute(select(BookingRow)).scalars().all()


# ---------------------------------------------------------------------------
# 1. 相对日期解析：可重复、不猜
# ---------------------------------------------------------------------------
def test_resolve_next_week_tuesday_from_friday():
    """2026-11-27 是周五，「下周二」应落在 2026-12-01。"""
    clock = DemoClock(today="2026-11-27")
    got = resolve_relative_date("下周二班安排搬运训练", clock)
    assert got is not None
    assert got["date"] == "2026-12-01", got
    assert got["timezone"] == "Asia/Shanghai"


def test_resolve_is_deterministic_across_calls():
    clock = DemoClock(today="2026-11-27")
    a = resolve_relative_date("下周二", clock)
    b = resolve_relative_date("下周二", clock)
    assert a == b


def test_resolve_unknown_returns_none_not_guess():
    clock = DemoClock(today="2026-11-27")
    assert resolve_relative_date("近期找个时间", clock) is None
    assert resolve_relative_date("", clock) is None


def test_resolve_bare_weekday_takes_next_future():
    """只说「周三」：从周五看，应取下一个周三（2026-12-02）。"""
    clock = DemoClock(today="2026-11-27")
    got = resolve_relative_date("周三", clock)
    assert got["date"] == "2026-12-02", got


# ---------------------------------------------------------------------------
# 2. 澄清：缺什么问什么，不替教师选
# ---------------------------------------------------------------------------
def test_clarify_asks_for_missing_date_and_time(env):
    out = env["graph"].clarify(env["teacher"], "安排搬运训练",
                               class_id=C1, lesson_id=env["lesson"]["lesson_id"])
    assert out["needs_clarification"] is True
    fields = {q["field"] for q in out["questions"]}
    assert "date" in fields
    assert "time_range" in fields


def test_clarify_resolves_date_when_utterance_has_it(env):
    out = env["graph"].clarify(
        env["teacher"], "下周二班安排机器人搬运训练", class_id=C1,
        lesson_id=env["lesson"]["lesson_id"], start="08:00", end="10:00")
    assert out["needs_clarification"] is False, out["questions"]
    assert out["resolved_date"]["date"] == "2026-12-01"


def test_clarify_asks_for_class_when_multiple_in_scope(env):
    multi = TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                        [C1, SYN["class_2"]], "T", "R")
    out = env["graph"].clarify(multi, "下周二安排训练",
                               lesson_id="L-ANY", start="08:00", end="10:00")
    fields = {q["field"] for q in out["questions"]}
    assert "class_id" in fields, out


# ---------------------------------------------------------------------------
# 3. 只读查证与提案：全程不写库
# ---------------------------------------------------------------------------
def test_verify_and_propose_write_nothing(env):
    before = len(_bookings(env))
    facts = env["graph"].verify(env["teacher"], C1, env["lesson"]["lesson_id"],
                                "2026-12-01", "08:00", "10:00")
    assert facts["wrote_anything"] is False
    assert facts["candidate_count"] > 0, "本班应有可评估的设备候选"
    out = env["graph"].propose(env["teacher"], C1, env["lesson"]["lesson_id"],
                               "2026-12-01", "08:00", "10:00")
    assert out["wrote_anything"] is False
    assert out["requires_teacher_approval"] is True
    assert out["proposal"] is not None, out
    assert len(out["proposal"]["holds"]) == 1
    assert len(_bookings(env)) == before, "提案阶段不得写任何预约"


def test_propose_terminates_when_lesson_missing(env):
    out = env["graph"].propose(env["teacher"], C1, "L-NOT-EXIST",
                               "2026-12-01", "08:00", "10:00")
    assert out["proposal"] is None
    assert out["terminated"] is True
    assert out["termination_reason"] in ("lesson_unavailable",
                                        "lesson_class_mismatch")


def test_propose_terminates_on_cross_class_lesson(env):
    other = TrustedContext.from_session("U-SYN-T2", Role.TEACHER, SYN["tenant"],
                                        [SYN["class_2"]], "T2", "R2")
    out = env["graph"].propose(other, SYN["class_2"], env["lesson"]["lesson_id"],
                               "2026-12-01", "08:00", "10:00")
    assert out["proposal"] is None
    assert out["terminated"] is True


# ---------------------------------------------------------------------------
# 4. 冲突 -> 有限条可解释替代，且仍不写库
# ---------------------------------------------------------------------------
def test_conflict_offers_explainable_alternatives(env):
    from src.business.resource_tree import ResourceTreeService as _RTS
    tree = env["tree"]
    nodes = tree.list_nodes(env["teacher"], C1)
    equipment = [n["node_id"] for n in nodes if n.get("kind") == "equipment"]
    if not equipment:
        # 未建资源树时，教师图按设备台账枚举；测试保持一致。
        from src.business.models import EquipmentRow as _Eq
        from src.contracts.class_ids import canonical as _canon
        with env["bus_sf"]() as s:
            equipment = [r.equipment_id for r in
                         s.execute(select(_Eq)).scalars().all()
                         if _canon(r.class_id) == _canon(C1)]
    assert equipment, "合成种子应有本班设备"

    # 占满所有设备在 08:00-10:00 的时段，制造冲突。
    booking = _RTS(env["bus_sf"])
    for i, rid in enumerate(equipment):
        booking.create_resource_booking(
            env["teacher"],
            {"operation_id": "OP-WP04-CONFLICT-%d" % i, "resource_id": rid,
             "date": "2026-12-01", "start": "08:00", "end": "10:00",
             "purpose": "预占"})

    before = len(_bookings(env))
    out = env["graph"].propose(env["teacher"], C1, env["lesson"]["lesson_id"],
                               "2026-12-01", "08:00", "10:00",
                               max_alternatives=3)
    assert out["wrote_anything"] is False
    assert len(_bookings(env)) == before, "给出替代也不得写库"

    if out["proposal"] is not None:
        # 有替代：必须带 why，且数量有限。
        alts = out.get("alternatives", [])
        assert len(alts) <= 3, "替代候选必须有上限"
        for a in alts:
            assert a.get("why"), "每条替代都要说明理由"
        assert out["proposal"]["holds"][0]["resource_id"]
    else:
        # 没有替代：必须明确终止原因。
        assert out["terminated"] is True
        assert out["termination_reason"]
