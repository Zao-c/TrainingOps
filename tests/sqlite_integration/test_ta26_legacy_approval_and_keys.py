# -*- coding: utf-8 -*-
"""TA-26：历史预约复用区间恢复与封锁重验、冲突回执、时段键兼容。

复验确认三处问题，本文件按验收方的复现条件写：

  P1 历史待审批行只有 `time_slot`（0/0），目录能唯一还原区间；封锁后审批仍 200。
  P1 旧时段键没有 `T` 分隔符时，`*split("T", 1)` 展开少一个参数 -> TypeError 500；
     日期写法 `2026-11-9` 与 `2026-11-09` 仍会父子重复占用。
  P2 审批识别到占用冲突，却按维修分支取字段 -> KeyError 500，审计还写成维修拒绝。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import requests as R  # noqa: E402

from tests.sqlite_integration.test_ta22_entrypoint_consistency import (  # noqa: E402
    DAY, DEVICE, ROOM, TEACHER, _legacy_row, _tree, holding_count, http, tree_book,
)
from tests.sqlite_integration.test_ta24_unified_booking_rules import _block_slot, key_only  # noqa: E402


def _detail(base, booking_id):
    resp = R.get(base + "/api/booking/detail", headers=TEACHER, timeout=10,
                 params={"booking_id": booking_id})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _approve(base, booking_id):
    return R.post(base + "/api/booking/approve", headers=TEACHER, timeout=10,
                  json={"booking_id": booking_id, "decision": "approved"})


def _availability(base, resource, start, end):
    return R.get(base + "/api/teacher/resource_availability", headers=TEACHER, timeout=10,
                 params={"resource_id": resource, "date": DAY,
                         "start": start, "end": end})


# ---------------------------------------------------------------------------
# P1：历史 0/0 预约也要复用区间恢复 + 封锁重验
# ---------------------------------------------------------------------------
def test_historical_zero_interval_approval_rechecks_catalog_block(http):
    base, app = http
    _tree(app)
    historical_id = "BK-TA26-OLD-INTERVAL"
    _legacy_row(app, historical_id, DEVICE, DAY + "T08:00", "TA26-OLD")
    _block_slot(app)

    available = _availability(base, DEVICE, "08:00", "09:00")
    assert available.status_code == 200, available.text
    assert available.json()["verdict"]["resource_status"] == "blocked"

    decision = _approve(base, historical_id)
    detail = _detail(base, historical_id)
    actions = [a["action"] for a in detail["audits"]]
    assert decision.status_code == 400, (decision.status_code, decision.text)
    assert detail["booking"]["status"] == "pending"
    assert "APPROVE_BOOKING" not in actions, actions
    assert "APPROVE_REFUSED_MAINTENANCE" in actions, actions


def test_historical_zero_interval_approves_when_catalog_is_open(http):
    """没有封锁时，历史 0/0 预约仍应能正常批准（不能因加严而卡死）。"""
    base, app = http
    _tree(app)
    historical_id = "BK-TA26-OLD-OK"
    _legacy_row(app, historical_id, DEVICE, DAY + "T08:00", "TA26-OLD-OK")
    assert _approve(base, historical_id).status_code == 200
    assert _detail(base, historical_id)["booking"]["status"] == "approved"


def test_unrecoverable_historical_interval_only_checks_resource_state(http):
    """目录无法还原（07:00 不在目录）时保留旧语义：不做封锁比对，仍可批准。"""
    base, app = http
    _tree(app)
    historical_id = "BK-TA26-OLD-NOCAT"
    _legacy_row(app, historical_id, DEVICE, DAY + "T07:00", "TA26-OLD-NOCAT")
    assert _approve(base, historical_id).status_code == 200


# ---------------------------------------------------------------------------
# P1：旧时段键兼容与日期规范化
# ---------------------------------------------------------------------------
def test_opaque_legacy_slot_key_does_not_break_endpoints(http):
    """没有 T 分隔符的旧键：相同键冲突、不同键放行、查询不 500。"""
    base, app = http
    _tree(app)
    first = key_only(base, "TA26-OPAQUE-1", "LEGACY-MON-A")
    assert first.status_code == 200, first.text

    duplicate = key_only(base, "TA26-OPAQUE-2", "LEGACY-MON-A")
    other = key_only(base, "TA26-OPAQUE-3", "LEGACY-MON-B")
    available = _availability(base, DEVICE, "08:00", "09:00")
    assert (duplicate.status_code, other.status_code, available.status_code) == (400, 200, 200), [
        duplicate.status_code, other.status_code, available.status_code,
        duplicate.text[:200], other.text[:200], available.text[:200]]
    assert holding_count(base) == 2
    assert available.json()["verdict"]["available"] is True


@pytest.mark.parametrize("legacy_first", [True, False], ids=["legacy-first", "tree-first"])
def test_equivalent_date_formats_collide_in_both_orders(http, legacy_first):
    base, app = http
    _tree(app)

    def legacy():
        return key_only(base, "TA26-DATE-L", DAY.replace("-09", "-9") + "T07:00")

    def new():
        return tree_book(base, "TA26-DATE-T", ROOM, "07:00", "08:00")

    first, second = (legacy(), new()) if legacy_first else (new(), legacy())
    assert first.status_code == 200, first.text
    assert (second.status_code, holding_count(base)) == (400, 1), (
        second.status_code, second.text)


# ---------------------------------------------------------------------------
# P2：占用冲突要返回 resource_conflict，不能记成维修拒绝
# ---------------------------------------------------------------------------
def test_approval_conflict_returns_business_error_not_500(http):
    base, app = http
    _tree(app)
    made = tree_book(base, "TA26-DUP-PARENT", ROOM, "07:00", "08:00")
    assert made.status_code == 200, made.text
    booking_id = made.json()["result"]["record_id"]
    _legacy_row(app, "BK-TA26-DUP-CHILD", DEVICE, DAY + "T7:00", "TA26-DUP")
    assert holding_count(base) == 2

    decision = _approve(base, booking_id)
    detail = _detail(base, booking_id)
    actions = [a["action"] for a in detail["audits"]]
    assert decision.status_code == 400, (decision.status_code, decision.text)
    assert decision.json()["detail"]["reason_code"] == "resource_conflict"
    assert detail["booking"]["status"] == "pending"
    assert "APPROVE_BOOKING" not in actions, actions
    assert "APPROVE_REFUSED_MAINTENANCE" not in actions, actions
