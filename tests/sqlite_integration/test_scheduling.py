# -*- coding: utf-8 -*-
"""阶段 4：设备排程提案的定向回归。

钉住五件事：
  1. 换档：原安排冲突但同设备有别的空闲时段 -> 给出替代安排；
  2. 相邻：紧接已占区间结束时刻开始 -> 可安排（半开区间）；
  3. 传导：整室被占 -> 其下设备同区间判冲突（祖先链）；
  4. 检修：设备报修 -> resource_in_maintenance，理由与正式入口一致；
  5. 只读：提案全程不新增任何行；无候选时给 no_candidate。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_scheduling.py
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from src.contracts import TrustedContext  # noqa: E402
from src.contracts.enums import Role  # noqa: E402
from src.persistence.seed import SYN  # noqa: E402


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "generate_semester", os.path.join(ROOT, "scripts", "generate_semester.py"))
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    base = tmp_path_factory.mktemp("sched")
    core = str(base / "core.db")
    biz = str(base / "core.db-bus.db")
    gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                 gen.DEFAULT_COURSE, source_mode="semester")
    from src.business import (
        ResourceTreeService, make_engine as be, make_session_factory as bf,
    )
    from src.business.booking import BookingService
    from src.business.scheduling import SchedulingProposer
    sf = bf(be("sqlite:///" + biz.replace(os.sep, "/")))
    ctx = TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                      SYN["tenant"], [SYN["class_1"]],
                                      "T", "R")
    return {"core": core, "biz": biz,
            "prop": SchedulingProposer(ResourceTreeService(sf)),
            "booking": BookingService(sf), "ctx": ctx}


def _counts(biz):
    import sqlite3
    c = sqlite3.connect(biz)
    try:
        return tuple(c.execute("select count(*) from %s" % t).fetchone()[0]
                     for t in ("bookings", "equipment_usage",
                               "repair_tickets", "audit_bookings"))
    finally:
        c.close()


def test_shift_to_free_slot_is_proposed(env):
    """原安排冲突，但同设备 10:00-12:00 空闲 -> 应给出替代安排。"""
    out = env["prop"].propose(env["ctx"], [{
        "lesson_key": "L-shift",
        "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "08:00", "end": "10:00"},
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "10:00", "end": "12:00"},
        ],
    }])
    assert out["summary"]["placed"] == 1
    p = out["placed"][0]
    assert p["start"] == "10:00" and p["end"] == "12:00"
    # 第一个候选的失败原因要留痕，便于解释「为什么换了档」
    assert p["tried"][0]["available"] is False
    assert p["tried"][0]["reason"] == "resource_conflict"


def test_adjacent_slot_is_allowed(env):
    """紧接已占区间结束时刻开始：半开区间不重叠，应可安排。"""
    out = env["prop"].propose(env["ctx"], [{
        "lesson_key": "L-adjacent",
        "candidates": [{"resource_id": "EQ-SYN-BUS-001",
                         "date": "2026-09-07",
                         "start": "12:00", "end": "14:00"}],
    }])
    assert out["summary"]["placed"] == 1


def test_room_occupancy_blocks_child_device(env):
    """整室已被占（08:00-10:00），其下设备同区间必须判冲突。"""
    out = env["prop"].propose(env["ctx"], [{
        "lesson_key": "L-room",
        "candidates": [{"resource_id": "EQ-SYN-BUS-001",
                         "date": "2026-09-07",
                         "start": "08:30", "end": "09:30"}],
    }])
    assert out["summary"]["unplaced"] == 1
    u = out["unplaced"][0]
    assert u["reason"] == "resource_conflict"


def test_maintenance_is_reported_as_such(env):
    """设备报修后，提案理由必须是 resource_in_maintenance，不能笼统说冲突。"""
    repair = env["booking"].report_repair(env["ctx"], {
        "equipment_id": "EQ-SYN-BUS-002",
        "description": "SCHED 定向测试检修"})
    out = env["prop"].propose(env["ctx"], [{
        "lesson_key": "L-maint",
        "candidates": [{"resource_id": "EQ-SYN-BUS-002",
                         "date": "2026-09-07",
                         "start": "10:00", "end": "12:00"}],
    }])
    assert out["summary"]["unplaced"] == 1
    assert out["unplaced"][0]["reason"] == "resource_in_maintenance"
    env["booking"].close_repair(env["ctx"], repair.record_id)


def test_no_candidate_is_reported(env):
    out = env["prop"].propose(env["ctx"], [
        {"lesson_key": "L-empty", "candidates": []},])
    assert out["unplaced"][0]["reason"] == "no_candidate"


def test_proposal_never_writes(env):
    """提案全程只读：四张表的行数必须前后一致。"""
    before = _counts(env["biz"])
    env["prop"].propose(env["ctx"], [
        {"lesson_key": "L-a", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "10:00", "end": "12:00"}]},
        {"lesson_key": "L-b", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "08:00", "end": "10:00"}]},
    ])
    after = _counts(env["biz"])
    assert before == after, "提案写库了：%r -> %r" % (before, after)


def test_proposal_is_repeatable(env):
    """同一输入重复运行，结论必须完全一致（可复现）。"""
    reqs = [{"lesson_key": "L-rep", "candidates": [
        {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
         "start": "10:00", "end": "12:00"}]}]
    a = env["prop"].propose(env["ctx"], reqs)
    b = env["prop"].propose(env["ctx"], reqs)
    assert a["summary"] == b["summary"]
    assert [(p["start"], p["end"]) for p in a["placed"]] == \
           [(p["start"], p["end"]) for p in b["placed"]]


# ---------------------------------------------------------------------------
# 返工：批内避让 + CLI 只读保护
# ---------------------------------------------------------------------------
def test_second_lesson_avoids_first_batch_slot(env):
    """同一批里两节课争同一档：第二节必须换到下一档，而不是也选中同一档。

    返工前：propose() 逐项只查库里的已有占用，前面刚选中的课次不参与
    后面判断，于是两节课都排进 10:00-12:00——单看每条都合法，
    合在一起根本排不进去。
    """
    out = env["prop"].propose(env["ctx"], [
        {"lesson_key": "A", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "10:00", "end": "12:00"}]},
        {"lesson_key": "B", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "10:00", "end": "12:00"},
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "12:00", "end": "14:00"}]},
    ])
    assert out["summary"]["placed"] == 2
    spans = {(p["lesson_key"], p["start"], p["end"]) for p in out["placed"]}
    assert ("A", "10:00", "12:00") in spans
    assert ("B", "12:00", "14:00") in spans, spans
    # B 的第一个候选要留下被同批阻挡的痕迹，便于解释为什么换档
    b = next(p for p in out["placed"] if p["lesson_key"] == "B")
    assert b["tried"][0]["reason"] == "batch_conflict"
    assert b["tried"][0]["blocked_by"] == "A"


def test_room_blocks_child_device_within_batch(env):
    """整室与下属设备不得同时排入：层级规则在批内同样生效。"""
    out = env["prop"].propose(env["ctx"], [
        {"lesson_key": "ROOM", "candidates": [
            {"resource_id": "ROOM-C1SYN", "date": "2027-03-01",
             "start": "10:00", "end": "12:00"}]},
        {"lesson_key": "EQ", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-03-01",
             "start": "10:30", "end": "11:30"}]},
    ])
    assert out["summary"]["placed"] == 1
    assert out["summary"]["unplaced"] == 1
    u = out["unplaced"][0]
    assert u["lesson_key"] == "EQ"
    assert u["reason"] == "batch_conflict"
    assert u["tried"][0]["blocked_by"] == "ROOM"


def test_adjacent_within_batch_is_allowed(env):
    """批内相邻时段不冲突（半开区间）：10:00-12:00 与 12:00-14:00。"""
    out = env["prop"].propose(env["ctx"], [
        {"lesson_key": "N1", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-04-01",
             "start": "10:00", "end": "12:00"}]},
        {"lesson_key": "N2", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-04-01",
             "start": "12:00", "end": "14:00"}]},
    ])
    assert out["summary"]["placed"] == 2


def test_same_slot_different_date_is_allowed(env):
    """不同日期的同一时段互不相干，可各自安排。"""
    out = env["prop"].propose(env["ctx"], [
        {"lesson_key": "D1", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-05-01",
             "start": "10:00", "end": "12:00"}]},
        {"lesson_key": "D2", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-05-02",
             "start": "10:00", "end": "12:00"}]},
    ])
    assert out["summary"]["placed"] == 2


def test_sibling_devices_can_share_same_slot(env):
    requests = [
        {"lesson_key": resource, "candidates": [{"resource_id": resource,
         "date": "2027-05-01", "start": "10:00", "end": "12:00"}]}
        for resource in ("EQ-SYN-BUS-001", "EQ-SYN-BUS-002")
    ]
    proposal = env["prop"].propose(env["ctx"], requests)
    assert proposal["summary"]["placed"] == 2


def test_cli_rejects_database_hardlink_as_json_output(env, tmp_path):
    import shutil
    import subprocess
    from pathlib import Path

    core = Path(env["core"])
    biz = tmp_path / "business.db"
    shutil.copyfile(env["biz"], biz)
    alias = tmp_path / "output.json"
    os.link(biz, alias)
    before = biz.read_bytes()
    result = subprocess.run([
        sys.executable, os.path.join(ROOT, "scripts", "propose_schedule.py"),
        "--core", str(core), "--biz", str(biz), "--json", str(alias),
    ], capture_output=True)
    assert result.returncode == 2
    assert biz.read_bytes() == before


def test_batch_occupancy_never_touches_database(env):
    """批内占用只存在于内存：提案前后业务表行数必须一致。"""
    before = _counts(env["biz"])
    env["prop"].propose(env["ctx"], [
        {"lesson_key": "M1", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-06-01",
             "start": "10:00", "end": "12:00"}]},
        {"lesson_key": "M2", "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-06-01",
             "start": "10:00", "end": "12:00"}]},
    ])
    assert before == _counts(env["biz"])
