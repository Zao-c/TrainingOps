# -*- coding: utf-8 -*-
"""TA-24：把三种请求形状收进同一套预约判定，并修冲突兜底与重试规范化。

独立复验列出的三处问题，本质是同一件事：判定散落在各入口，**输入形状不同**就走
不同的检查。本文件按验收方的复现条件写，覆盖三种请求形状：

  A 旧页面只传时段键      POST /api/booking/create  {equipment_id, time_slot}
  B 旧完整区间            POST /api/booking/create  {+slot_date/start/end}
  C 新区间入口            POST /api/booking/resource_create

  P1 整室检修 / 目录 blocked 时，A 与 C 仍能落库（B 已正确）。
  P1 无目录记录时，同链同起点的兜底随提交顺序变化。
  P2 首次写入规范化日期后，完全相同请求的重试被判成改约。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import requests as R  # noqa: E402
from sqlalchemy import select  # noqa: E402

from src.business.models import TimeSlotRow  # noqa: E402
from tests.sqlite_integration.test_ta22_entrypoint_consistency import (  # noqa: E402
    C1, DAY, DEVICE, ROOM, STUDENT, TEACHER, WS_A, WS_B, _tree, holding_count,
    http, legacy_book, tree_book,
)


def key_only(base, operation_key, slot, equipment_id=DEVICE):
    """请求形状 A：现有页面只给设备 + 时段键。"""
    return R.post(base + "/api/booking/create", headers=STUDENT, timeout=10, json={
        "operation_id": operation_key, "equipment_id": equipment_id,
        "time_slot": slot, "purpose": "Synthetic existing page request",
    })


def old_slot_verdict(base, start="08:00"):
    resp = R.get(base + "/api/booking/slots", headers=STUDENT, timeout=10,
                 params={"equipment_id": DEVICE, "date": DAY})
    assert resp.status_code == 200, resp.text
    return next(s for s in resp.json()["slots"] if s["start"] == start)


def _block_slot(app, start="08:00", end="09:00", equipment_id=DEVICE):
    with app.extended.Session() as s:
        row = s.execute(select(TimeSlotRow).where(
            TimeSlotRow.equipment_id == equipment_id, TimeSlotRow.date == DAY,
            TimeSlotRow.start == start, TimeSlotRow.end == end)).scalar_one()
        row.status = "blocked"
        s.commit()


# ---------------------------------------------------------------------------
# P1：封锁 / 检修必须对三种请求形状一致生效
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("shape", ["key-only", "full-interval", "tree"])
@pytest.mark.parametrize("restriction", ["room-maintenance", "catalog-blocked"])
def test_restriction_blocks_all_three_request_shapes(http, restriction, shape):
    base, app = http
    teacher = _tree(app)
    if restriction == "room-maintenance":
        app.extended.resource_tree.set_resource_status(teacher, ROOM, "in_repair")
    else:
        _block_slot(app)

    listed = old_slot_verdict(base)
    assert listed["available"] is False, listed

    tag = restriction + "-" + shape
    if shape == "key-only":
        resp = key_only(base, "TA24-" + tag, DAY + "T08:00")
    elif shape == "full-interval":
        resp = legacy_book(base, "TA24-" + tag)
    else:
        target = ROOM if restriction == "room-maintenance" else DEVICE
        resp = tree_book(base, "TA24-" + tag, target, "08:00", "09:00")
    assert resp.status_code == 400, (shape, resp.status_code, resp.text)
    assert resp.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"
    assert holding_count(base) == 0


def test_tree_availability_reports_blocked_catalog_slot(http):
    """新区间可用性查询也必须看到目录封锁。"""
    base, app = http
    _tree(app)
    _block_slot(app)
    verdict = R.get(base + "/api/teacher/resource_availability", headers=TEACHER,
                    timeout=10, params={"resource_id": DEVICE, "date": DAY,
                                       "start": "08:00", "end": "09:00"}).json()["verdict"]
    assert verdict["available"] is False, verdict
    assert verdict["reason"] == "resource_in_maintenance"


def test_uncatalogued_slot_is_still_allowed_when_no_restriction(http):
    """目录没有定义的时间，只要满足其余规则仍可预约（不能因收口而误伤）。"""
    base, app = http
    _tree(app)
    resp = tree_book(base, "TA24-FREE", WS_B, "07:00", "08:00")
    assert resp.status_code == 200, resp.text


def test_legal_and_adjacent_and_siblings_still_pass(http):
    """正常、相邻、兄弟资源继续放行。"""
    base, app = http
    _tree(app)
    assert legacy_book(base, "TA24-OK-1").status_code == 200
    assert legacy_book(base, "TA24-OK-2", start="10:00", end="11:00").status_code == 200
    a = tree_book(base, "TA24-SIB-A", WS_A, "13:00", "14:00")
    b = tree_book(base, "TA24-SIB-B", WS_B, "13:00", "14:00")
    assert a.status_code == 200 and b.status_code == 200
    assert holding_count(base) == 4


# ---------------------------------------------------------------------------
# P1：无目录记录时，同链同起点的兜底与提交顺序无关
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("legacy_first", [True, False], ids=["legacy-first", "tree-first"])
def test_uncatalogued_key_with_exact_parent_slot_conflicts_in_both_orders(http, legacy_first):
    base, app = http
    _tree(app)

    def old():
        return key_only(base, "TA24-UNC-L", DAY + "T07:00")

    def new():
        return tree_book(base, "TA24-UNC-T", ROOM, "07:00", "08:00")

    first, second = (old(), new()) if legacy_first else (new(), old())
    assert first.status_code == 200, first.text
    assert (second.status_code, holding_count(base)) == (400, 1), (
        second.status_code, second.text)
    assert second.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"


# ---------------------------------------------------------------------------
# P2：首次规范化后，完全相同的请求重试仍返回原回执
# ---------------------------------------------------------------------------
def test_identical_request_replays_after_date_normalization(http):
    base, app = http
    _tree(app)
    raw = DAY.replace("-09", "-9") + "T08:00"   # 2026-11-9T08:00
    initial = key_only(base, "TA24-IDEM", raw)
    assert initial.status_code == 200, initial.text
    original = initial.json()["result"]
    assert original["extra"]["time_slot"] == DAY + "T08:00"

    replay = key_only(base, "TA24-IDEM", raw)
    assert replay.status_code == 200, replay.text
    receipt = replay.json()["result"]
    assert (receipt["created"], receipt["record_id"]) == (False, original["record_id"])
    assert holding_count(base) == 1


def test_changed_target_still_rejected_after_normalization(http):
    """加严重试不能放宽改约：换时段仍要拒绝。"""
    base, app = http
    _tree(app)
    assert legacy_book(base, "TA24-CHG").status_code == 200
    moved = legacy_book(base, "TA24-CHG", start="10:00", end="11:00")
    assert moved.status_code == 400, moved.text
    assert moved.json()["detail"]["reason_code"] == "operation_id_content_mismatch"
    assert holding_count(base) == 1
