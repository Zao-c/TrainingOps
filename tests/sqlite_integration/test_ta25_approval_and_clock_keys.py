# -*- coding: utf-8 -*-
"""TA-25：审批时的档期封锁重验 + 时段键规范化。

复验确认两处 P1，本文件按验收方的复现条件写：

  P1 学生提交后设备档期被封锁，教师仍能批准原预约（审批只重查资源维修状态，
     没查档期封锁）。两种来源（旧页面 / 新区间入口）都要覆盖。
  P1 `7:00` 与 `07:00` 是同一时刻，但落库与比较用的是原始字符串，
     于是整室与子设备各写一笔，两种提交顺序都重复占用。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import requests as R  # noqa: E402
from sqlalchemy import select  # noqa: E402

from src.business.models import BookingRow  # noqa: E402
from tests.sqlite_integration.test_ta22_entrypoint_consistency import (  # noqa: E402
    C1, DAY, DEVICE, ROOM, STUDENT, TEACHER, WS_A, WS_B, _tree, holding_count,
    http, legacy_book, tree_book,
)
from tests.sqlite_integration.test_ta24_unified_booking_rules import _block_slot, key_only  # noqa: E402


def _approve(base, booking_id, decision="approved"):
    return R.post(base + "/api/booking/approve", headers=TEACHER, timeout=10,
                  json={"booking_id": booking_id, "decision": decision})


def _detail(base, booking_id):
    resp = R.get(base + "/api/booking/detail", headers=TEACHER, timeout=10,
                 params={"booking_id": booking_id})
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# P1：审批必须重验档期封锁（两种预约来源）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("origin", ["legacy-page", "resource-interval"])
def test_approval_rechecks_catalog_block_after_submission(http, origin):
    base, app = http
    _tree(app)
    if origin == "legacy-page":
        first = key_only(base, "TA25-PENDING", DAY + "T08:00")
    else:
        first = tree_book(base, "TA25-PENDING", DEVICE, "08:00", "09:00")
    assert first.status_code == 200, first.text
    booking_id = first.json()["result"]["record_id"]

    _block_slot(app)
    assert legacy_book(base, "TA25-NEW").status_code == 400

    decision = _approve(base, booking_id)
    body = _detail(base, booking_id)
    actions = [a["action"] for a in body["audits"]]
    assert decision.status_code == 400, (decision.status_code, decision.text)
    assert body["booking"]["status"] == "pending"
    assert "APPROVE_BOOKING" not in actions, actions
    assert decision.json()["detail"]["reason_code"] == "resource_in_maintenance"
    assert "APPROVE_REFUSED_MAINTENANCE" in actions, actions


def test_approval_works_after_block_is_lifted(http):
    """解除封锁后，同一申请可正常批准（拒绝不能是永久死路）。"""
    base, app = http
    _tree(app)
    first = key_only(base, "TA25-LIFT", DAY + "T08:00")
    assert first.status_code == 200, first.text
    booking_id = first.json()["result"]["record_id"]

    _block_slot(app)
    assert _approve(base, booking_id).status_code == 400
    with app.extended.Session() as s:
        from src.business.models import TimeSlotRow
        row = s.execute(select(TimeSlotRow).where(
            TimeSlotRow.equipment_id == DEVICE, TimeSlotRow.date == DAY,
            TimeSlotRow.start == "08:00", TimeSlotRow.end == "09:00")).scalar_one()
        row.status = "open"
        s.commit()
    assert _approve(base, booking_id).status_code == 200
    assert _detail(base, booking_id)["booking"]["status"] == "approved"


def test_approval_still_refused_when_resource_in_repair(http):
    """保留既有维修拒绝用例：封锁修复不能取代资源维修判定。"""
    base, app = http
    teacher = _tree(app)
    first = tree_book(base, "TA25-REPAIR", WS_A, "08:00", "09:00")
    assert first.status_code == 200, first.text
    booking_id = first.json()["result"]["record_id"]
    app.extended.resource_tree.set_resource_status(teacher, ROOM, "in_repair")
    decision = _approve(base, booking_id)
    assert decision.status_code == 400, decision.text
    assert decision.json()["detail"]["reason_code"] == "resource_in_maintenance"
    assert _detail(base, booking_id)["booking"]["status"] == "pending"


# ---------------------------------------------------------------------------
# P1：等价时间写法必须收敛到同一规范键
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("legacy_first", [True, False], ids=["legacy-first", "tree-first"])
def test_equivalent_clock_formats_collide_in_both_orders(http, legacy_first):
    base, app = http
    _tree(app)

    def old():
        return key_only(base, "TA25-CLOCK-L", DAY + "T07:00")

    def new():
        return tree_book(base, "TA25-CLOCK-T", ROOM, "7:00", "08:00")

    first, second = (old(), new()) if legacy_first else (new(), old())
    assert first.status_code == 200, first.text
    assert (second.status_code, holding_count(base)) == (400, 1), (
        second.status_code, second.text)
    assert second.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"


def test_tree_write_normalizes_slot_key(http):
    """新区间入口落库的 time_slot 必须是规范形式（HH:MM），不是原始输入。"""
    base, app = http
    _tree(app)
    resp = tree_book(base, "TA25-NORM", ROOM, "7:00", "8:30")
    assert resp.status_code == 200, resp.text
    record_id = resp.json()["result"]["record_id"]
    with app.extended.Session() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == record_id)).scalars().first()
        assert row.time_slot == DAY + "T07:00", row.time_slot
        assert (row.start_min, row.end_min) == (420, 510)


def test_adjacent_and_siblings_still_allowed_after_normalization(http):
    """规范化不能把相邻时段与兄弟工位误判成冲突。"""
    base, app = http
    _tree(app)
    assert tree_book(base, "TA25-ADJ-1", ROOM, "13:00", "14:00").status_code == 200
    assert tree_book(base, "TA25-ADJ-2", ROOM, "14:00", "15:00").status_code == 200
    a = tree_book(base, "TA25-SIB-A", WS_A, "15:00", "16:00")
    b = tree_book(base, "TA25-SIB-B", WS_B, "15:00", "16:00")
    assert a.status_code == 200 and b.status_code == 200
    assert holding_count(base) == 4
