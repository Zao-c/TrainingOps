# -*- coding: utf-8 -*-
"""阶段 2 返工：按班排课 -> 设备预约 -> 实际使用，必须是一条真的链。

背景（独立复验抓到的缺陷）
-------------------------
把一班样例改成 10:00-12:00、二班改成 12:00-14:00 后，生成仍然退出 0，
但 SQL 显示**两个班首周课次都排在 10:00**，而实际使用关联的预约仍是
08:00-10:00。原因是：

  1. 课次查排课只按周取**首条**，不看班级；
  2. 已使用预约的时段**写死**在代码里。

于是看板会显示「这节课 10 点开始，但学生 8 点就上机了」——链在中间断开。

这个文件把链钉住：改输入 -> 课次时间变 -> 预约时间跟着变 -> 使用记录
仍然连到那笔预约和所属任务版本。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relpath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def gen():
    return _load("generate_semester", os.path.join("scripts",
                                                     "generate_semester.py"))


@pytest.fixture(scope="module")
def src():
    return _load("semester_sources", os.path.join("scripts",
                                                   "semester_sources.py"))


def _staggered_samples(src):
    """复验用的反例：一班 10:00-12:00，二班 12:00-14:00，冲突 11:00-13:00。"""
    oulad = src.oulad_sample()
    unitime = json.loads(json.dumps(src.unitime_sample()))
    unitime["schedule"][0]["startSlot"] = "10:00"
    unitime["schedule"][0]["endSlot"] = "12:00"
    unitime["schedule"][1]["startSlot"] = "12:00"
    unitime["schedule"][1]["endSlot"] = "14:00"
    unitime["conflicting"][0]["startSlot"] = "11:00"
    unitime["conflicting"][0]["endSlot"] = "13:00"
    return {"oulad": oulad, "unitime": unitime}


@pytest.fixture(scope="module")
def staggered(gen, src, tmp_path_factory):
    base = tmp_path_factory.mktemp("staggered")
    core = str(base / "core.db")
    biz = str(base / "biz.db")
    m = gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                     gen.DEFAULT_COURSE, source_mode="semester",
                     seed=gen.DEFAULT_SEED,
                     source_inputs=_staggered_samples(src))
    return m, core, biz, gen


def _q(db, sql, params=()):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, params).fetchall()
    finally:
        c.close()


def test_source_fingerprint_covers_the_supplied_schedule(staggered, src):
    manifest, _, _, _ = staggered
    sample = _staggered_samples(src)["unitime"]
    payload = json.dumps(sample, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    assert manifest["source"]["sources"]["unitime"]["sha256"] == hashlib.sha256(payload).hexdigest()


def test_schedule_selection_matches_full_class_key_and_week(gen):
    rows = [
        {"class_key": "OLD-C1-SYN-ROB-SEM", "course": "ROB-SEM", "weeks": [1]},
        {"class_key": "C1-SYN-ROB-SEM", "course": "ROB-SEM", "weeks": [2]},
        {"class_key": "C1-SYN-ROB-SEM", "course": "ROB-SEM", "weeks": [1]},
    ]
    assert gen.schedule_for_class({"schedule": rows}, "C1-SYN", 1) == rows[2]


def test_classes_use_their_own_schedule(staggered):
    """一班课次 10:00，二班课次 12:00——按班匹配，不是按周取首条。"""
    m, core, _, gen = staggered
    c1, c2 = gen.DEFAULT_CLASSES[0], gen.DEFAULT_CLASSES[1]
    rows = _q(core, "select class_id, sequence_no, scheduled_at from lessons "
                    "where sequence_no = 1 order by class_id")
    by_class = {r[0]: r[2] for r in rows}
    assert by_class[c1].endswith("T10:00:00"), by_class
    assert by_class[c2].endswith("T12:00:00"), by_class
    # 清单也必须记同一件事，否则按清单追溯会显示错的时刻。
    w1 = {x["class_id"]: x for x in m["lessons"] if x["week"] == 1}
    assert w1[c1]["scheduled_at"].endswith("T10:00:00")
    assert w1[c2]["scheduled_at"].endswith("T12:00:00")
    # 排课条目标识要记下来，方便独立对账
    assert w1[c1]["schedule_key"] == "C1-SYN-ROB-SEM"
    assert w1[c2]["schedule_key"] == "C2-SYN-ROB-SEM"
    assert w1[c1]["schedule_interval"] == ["10:00", "12:00"]
    assert w1[c2]["schedule_interval"] == ["12:00", "14:00"]


def test_used_booking_follows_the_schedule(staggered):
    """已使用预约必须是 10:00-12:00，跟着一班排课走，而不是写死 08:00-10:00。"""
    m, core, biz, gen = staggered
    used = next(x for x in m["bookings"] if x["label"] == "used")
    assert used["start"] == "10:00", used
    assert used["end"] == "12:00", used
    assert used["time_source"] == "unitime.schedule"
    assert used["schedule_key"] == "C1-SYN-ROB-SEM"
    # SQL 里的区间必须与清单一致（清单不能自说自话）
    row = _q(biz, "select start_min, end_min, status from bookings "
                  "where booking_id = ?", (used["booking_id"],))
    assert row, "清单里的预约在库里查不到"
    start_min, end_min, status = row[0]
    assert (start_min, end_min) == (600, 720), (start_min, end_min)
    assert status == "released"


def test_usage_links_back_to_booking_and_task(staggered):
    """使用记录必须连到那笔预约，预约必须连到该班第 1 周的任务版本。"""
    m, core, biz, gen = staggered
    used = next(x for x in m["bookings"] if x["label"] == "used")
    usage = _q(biz, "select booking_id, training_run_id, status, source "
                    "from equipment_usage")
    assert len(usage) == 1
    u_booking, u_run, u_status, u_source = usage[0]
    assert u_booking == used["booking_id"], "使用记录没连到这笔预约"
    assert u_run == used["training_run_id"]
    assert u_status == "released" and u_source == "booking_start"
    # 预约 -> 训练运行 -> 任务版本，这条链要在库里查得通
    rev = _q(core, "select task_version_id, lesson_id from lesson_task_versions "
                  "where lesson_id = ?", (used["lesson_id"],))
    assert rev and rev[0][0] == used["task_version_id"]
    # 该任务版本属于一班第 1 周
    lesson = _q(core, "select class_id, sequence_no from lessons "
                     "where lesson_id = ?", (used["lesson_id"],))
    assert lesson[0][0] == gen.DEFAULT_CLASSES[0]
    assert lesson[0][1] == 1


def test_staggered_conflict_still_rejected(staggered):
    """冲突条目改成 11:00-13:00 后仍须被拒，且库里不多预约。"""
    m, _, _, _ = staggered
    sc = m["boundaries"]["schedule_conflict"]
    assert sc["rejected"] is True
    assert sc["reason_code"] == "resource_conflict"
    assert sc["conflict_entry"]["interval"] == ["11:00", "13:00"]
    counts = sc["booking_count"]
    assert counts["after_conflict"] == counts["after_base"]
    assert counts["after_base"] == counts["before_base"] + 1


def test_default_samples_still_produce_0800(gen, src, tmp_path_factory):
    """内置样例仍是 08:00-10:00，确认改动没有顺手改掉默认行为。"""
    base = tmp_path_factory.mktemp("default")
    m = gen.generate(str(base / "c.db"), str(base / "b.db"),
                     gen.DEFAULT_START, gen.DEFAULT_WEEKS, gen.DEFAULT_COURSE,
                     source_mode="semester", seed=gen.DEFAULT_SEED)
    used = next(x for x in m["bookings"] if x["label"] == "used")
    assert (used["start"], used["end"]) == ("08:00", "10:00")
    assert used["time_source"] == "unitime.schedule"


def test_two_staggered_runs_are_logically_identical(gen, src, tmp_path_factory):
    """错时输入同样要能重建：两次生成逻辑一致。"""
    base = tmp_path_factory.mktemp("staggered2")
    samples = _staggered_samples(src)
    runs = []
    for tag in ("a", "b"):
        core = str(base / (tag + "-core.db"))
        biz = str(base / (tag + "-biz.db"))
        m = gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                         gen.DEFAULT_COURSE, source_mode="semester",
                         seed=gen.DEFAULT_SEED, source_inputs=samples)
        runs.append((m, core, biz))
    def key(m):
        return json.dumps({
            "lessons": [(x["class_id"], x["week"], x["lesson_title"],
                         x["scheduled_at"], x["schedule_key"])
                        for x in m["lessons"]],
            "bookings": [(x["label"], x["start"], x["end"], x["final_status"])
                         for x in m["bookings"]],
        }, sort_keys=True)
    assert key(runs[0][0]) == key(runs[1][0])
    # 物理 ID 仍必须不同
    assert runs[0][0]["lessons"][0]["lesson_id"] != runs[1][0]["lessons"][0]["lesson_id"]
