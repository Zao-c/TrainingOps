# -*- coding: utf-8 -*-
"""TA-23：修旧预约入口的时段解析、共享判定与回执结束时间校验。

三处问题都来自独立复验的真实 HTTP 边界测试，本文件按**验收方的复现条件**写：

  P1 只传已登记时段键（不带 slot_start/slot_end）时，旧入口把请求区间当成 0/0，
     目录明明能唯一识别 08:00-09:00，却仍与整室 08:30-09:30 并存。
  P1 旧档期查询与旧创建只看设备本身和精确时段键，看不到整室占用与整室检修；
     而新资源查询两者都能看到——同一资源在两个入口得出不同结论。
  P2 旧回执只比设备 + 开始时间，保持同键同开始、把结束改成 09:30 仍返回旧回执。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import requests as R  # noqa: E402

from src.persistence.seed import SYN  # noqa: E402
from tests.sqlite_integration.test_ta22_entrypoint_consistency import (  # noqa: E402
    C1, DAY, DEVICE, ROOM, STUDENT, TEACHER, WS_A, _tree, holding_count,
    http, legacy_book, tree_book,
)


# ---------------------------------------------------------------------------
# P1：只给时段键的客户端，也必须按目录解析出的区间参与判定
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("legacy_first", [True, False], ids=["legacy-first", "tree-first"])
def test_slot_key_only_request_resolves_interval_from_catalog(http, legacy_first):
    """只传 time_slot（现有页面的请求形状）也要挡住重叠。"""
    base, app = http
    _tree(app)

    def legacy():
        return R.post(base + "/api/booking/create", headers=STUDENT, timeout=10, json={
            "operation_id": "TA23-SLOTKEY", "equipment_id": DEVICE,
            "time_slot": DAY + "T08:00", "purpose": "existing client shape",
        })

    def tree():
        return tree_book(base, "TA23-TREE", ROOM, "08:30", "09:30")

    first, second = (legacy(), tree()) if legacy_first else (tree(), legacy())
    assert first.status_code == 200, first.text
    assert second.status_code == 400, (second.status_code, second.text)
    assert second.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"
    assert holding_count(base) == 1


def test_slot_key_only_resolves_registered_interval_on_write(http):
    """目录能唯一识别时，落库的是 08:00-09:00 的真实区间，不是 0/0。"""
    base, app = http
    _tree(app)
    created = R.post(base + "/api/booking/create", headers=STUDENT, timeout=10, json={
        "operation_id": "TA23-INTERVAL", "equipment_id": DEVICE,
        "time_slot": DAY + "T08:00", "purpose": "existing client shape",
    })
    assert created.status_code == 200, created.text
    from sqlalchemy import select
    from src.business.models import BookingRow
    with app.extended.Session() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.operation_id == "TA23-INTERVAL")).scalars().first()
        assert (row.start_min, row.end_min) == (480, 540), (row.start_min, row.end_min)
        assert row.booking_date == DAY


def test_unresolvable_slot_key_keeps_exact_match_semantics(http):
    """目录无法识别（无候选）时保持旧语义：不做区间判定，也不臆造区间。"""
    base, app = http
    _tree(app)
    # 07:00 不在种子目录里
    created = R.post(base + "/api/booking/create", headers=STUDENT, timeout=10, json={
        "operation_id": "TA23-NOCAT", "equipment_id": DEVICE,
        "time_slot": DAY + "T07:00", "purpose": "no catalog entry",
    })
    assert created.status_code == 200, created.text
    from sqlalchemy import select
    from src.business.models import BookingRow
    with app.extended.Session() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.operation_id == "TA23-NOCAT")).scalars().first()
        assert (row.start_min, row.end_min) == (0, 0)


# ---------------------------------------------------------------------------
# P1：旧档期查询与旧创建必须看到层级占用与检修
# ---------------------------------------------------------------------------
def _old_slot(base, start="08:00"):
    resp = R.get(base + "/api/booking/slots", headers=STUDENT, timeout=10,
                 params={"equipment_id": DEVICE, "date": DAY})
    assert resp.status_code == 200, resp.text
    return next(s for s in resp.json()["slots"] if s["start"] == start)


def test_old_availability_sees_room_occupancy(http):
    base, app = http
    _tree(app)
    assert _old_slot(base)["available"] is True
    assert tree_book(base, "TA23-ROOM", ROOM, "08:30", "09:30").status_code == 200
    slot = _old_slot(base)
    assert slot["available"] is False, slot
    # 沿用既有对外文案（slot_already_booked），不为一处内部判定改名而破坏契约。
    assert slot["reason"] == "slot_already_booked"


def test_old_availability_and_create_see_room_maintenance(http):
    base, app = http
    teacher = _tree(app)
    app.extended.resource_tree.set_resource_status(teacher, ROOM, "in_repair")
    # 新入口已经正确
    verdict = R.get(base + "/api/teacher/resource_availability", headers=TEACHER, timeout=10,
                    params={"resource_id": DEVICE, "date": DAY,
                            "start": "08:00", "end": "09:00"}).json()["verdict"]
    assert verdict["reason"] == "resource_in_maintenance"
    # 旧查询与旧创建必须一致
    assert _old_slot(base)["available"] is False
    created = legacy_book(base, "TA23-REPAIR")
    assert created.status_code == 400, created.text
    assert holding_count(base) == 0


def test_nl_booking_candidates_exclude_room_occupied_slot(http):
    """自然语言预约走 list_slots 选候选，也必须排除被整室占用覆盖的时段。"""
    base, app = http
    _tree(app)
    assert tree_book(base, "TA23-NLROOM", ROOM, "08:30", "09:30").status_code == 200
    resp = R.post(base + "/api/booking/nl_query", headers=STUDENT, timeout=10, json={
        "utterance": "我想预约", "equipment_id": DEVICE, "date": DAY,
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    starts = [o["start"] for o in body.get("options", [])]
    assert "08:00" not in starts, body


# ---------------------------------------------------------------------------
# P2：旧回执必须比较完整区间
# ---------------------------------------------------------------------------
def test_legacy_retry_rejects_changed_end_same_start(http):
    base, app = http
    _tree(app)
    key = "TA23-END"
    original = legacy_book(base, key)
    assert original.status_code == 200, original.text

    exact = legacy_book(base, key)
    assert exact.status_code == 200
    assert exact.json()["result"]["record_id"] == original.json()["result"]["record_id"]
    assert exact.json()["result"]["created"] is False

    altered = legacy_book(base, key, end="09:30")
    assert altered.status_code == 400, (altered.status_code, altered.text)
    assert altered.json()["detail"]["reason_code"] == "operation_id_content_mismatch"
    assert holding_count(base) == 1


def test_legacy_slot_key_replay_still_works(http):
    """合法的旧时段键重放必须继续返回原回执（不能因为加严而误伤）。"""
    base, app = http
    _tree(app)
    payload = {"operation_id": "TA23-REPLAY", "equipment_id": DEVICE,
               "time_slot": DAY + "T08:00", "purpose": "existing client shape"}
    first = R.post(base + "/api/booking/create", headers=STUDENT, timeout=10, json=payload)
    assert first.status_code == 200, first.text
    again = R.post(base + "/api/booking/create", headers=STUDENT, timeout=10, json=payload)
    assert again.status_code == 200, again.text
    assert again.json()["result"]["record_id"] == first.json()["result"]["record_id"]
    assert again.json()["result"]["created"] is False
    assert holding_count(base) == 1
