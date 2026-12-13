# -*- coding: utf-8 -*-
"""TA-16：修复 TA-15 两个阻断问题 + 三条接入 HTTP 前的服务约束。

覆盖：
  1. 跨日不误判（同日仍拦截）；
  2. 独立工位同日同刻可各自落库，同一工位仍排他；
  3. 旧单设备同刻互斥语义不变；
  4. 设备挂载需要教师角色；
  5. 一台设备只能有一个有效父工位；
  6. 新预约首次成功写一条创建审计，重试不新增。

全部 100% 合成资源；SQLite 真实事务。PG 侧另有独立探针（见 var/TA-16）。
"""
import pytest
from sqlalchemy import select

from src.contracts import ContractError, FailCode, TrustedContext
from src.business import (
    BookingAuditRow, BookingRow, ResourceNodeInput, ResourceNodeRow,
    ResourceTreeService, SYN_BUS, init_db, make_engine, make_session_factory, seed_business,
)

T = SYN_BUS
C1 = T["class_1"]
ROOM, WS_A, WS_B = "ROOM-TA16", "WS-TA16-A", "WS-TA16-B"
D1, D2 = "2026-11-09", "2026-11-10"


def ctx(user, role):
    return TrustedContext.from_session(user, role, T["tenant"], [C1], "TRC-TA16", "REQ-TA16")


@pytest.fixture()
def tree():
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    svc = ResourceTreeService(sf)
    t = ctx(T["teacher"], "teacher")
    svc.create_node(t, ResourceNodeInput(kind="room", name="整室", node_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="A", node_id=WS_A, parent_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="B", node_id=WS_B, parent_id=ROOM), C1)
    return {"svc": svc, "sf": sf, "t": t}


def book(svc, t, res, start, end, op, date=D1):
    return svc.create_resource_booking(t, {
        "operation_id": op, "resource_id": res, "date": date,
        "start": start, "end": end, "purpose": "合成"}, class_id=C1)


def test_next_day_same_clock_is_available(tree):
    book(tree["svc"], tree["t"], ROOM, "09:00", "10:00", "T16-D1", D1)
    same = tree["svc"].check_availability(tree["t"], WS_A, D1, "09:15", "09:45")
    nxt = tree["svc"].check_availability(tree["t"], WS_A, D2, "09:15", "09:45")
    assert same["available"] is False and same["reason"] == "resource_conflict"
    assert nxt["available"] is True
    assert book(tree["svc"], tree["t"], WS_A, "09:15", "09:45", "T16-D2", D2).created


def test_same_day_still_conflicts(tree):
    book(tree["svc"], tree["t"], ROOM, "09:00", "10:00", "T16-S1", D1)
    with pytest.raises(ContractError) as e:
        book(tree["svc"], tree["t"], ROOM, "09:15", "09:45", "T16-S2", D1)
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_sibling_workstations_both_commit_same_slot(tree):
    a = book(tree["svc"], tree["t"], WS_A, "13:00", "14:00", "T16-W1")
    avail_b = tree["svc"].check_availability(tree["t"], WS_B, D1, "13:00", "14:00")
    b = book(tree["svc"], tree["t"], WS_B, "13:00", "14:00", "T16-W2")
    assert a.created and b.created and avail_b["available"] is True
    with tree["sf"]() as s:
        rows = s.execute(select(BookingRow.resource_id, BookingRow.equipment_id).where(
            BookingRow.operation_id.in_(("T16-W1", "T16-W2")))).all()
    assert len(rows) == 2
    assert all(r[1] == "" for r in rows)


def test_same_workstation_same_slot_is_exclusive(tree):
    book(tree["svc"], tree["t"], WS_A, "13:00", "14:00", "T16-X1")
    with pytest.raises(ContractError) as e:
        book(tree["svc"], tree["t"], WS_A, "13:00", "14:00", "T16-X2")
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_legacy_equipment_hold_still_excludes(tree):
    eq = T["equipment_1"]
    book(tree["svc"], tree["t"], eq, "15:00", "16:00", "T16-E1")
    with pytest.raises(ContractError) as e:
        book(tree["svc"], tree["t"], eq, "15:00", "16:00", "T16-E2")
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_two_equipments_same_slot_ok(tree):
    a = book(tree["svc"], tree["t"], T["equipment_1"], "15:00", "16:00", "T16-Q1")
    b = book(tree["svc"], tree["t"], T["equipment_2"], "15:00", "16:00", "T16-Q2")
    assert a.created and b.created


def test_mount_requires_teacher(tree):
    with pytest.raises(ContractError) as e:
        tree["svc"].attach_equipment(ctx(T["student_a"], "student"), T["equipment_1"], WS_A)
    assert e.value.fail_code is FailCode.FAIL_AUTHZ
    with tree["sf"]() as s:
        holders = s.execute(select(ResourceNodeRow.node_id).where(
            ResourceNodeRow.equipment_parent_id == T["equipment_1"])).scalars().all()
    assert holders == []


def test_equipment_has_single_parent(tree):
    tree["svc"].attach_equipment(tree["t"], T["equipment_1"], WS_A)
    with pytest.raises(ContractError) as e:
        tree["svc"].attach_equipment(tree["t"], T["equipment_1"], WS_B)
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    with tree["sf"]() as s:
        holders = s.execute(select(ResourceNodeRow.node_id).where(
            ResourceNodeRow.equipment_parent_id == T["equipment_1"])).scalars().all()
    assert holders == [WS_A]


def test_create_writes_exactly_one_audit(tree):
    first = book(tree["svc"], tree["t"], T["equipment_1"], "09:00", "10:00", "T16-A1")
    again = book(tree["svc"], tree["t"], T["equipment_1"], "09:00", "10:00", "T16-A1")
    assert first.created and not again.created
    assert first.record_id == again.record_id
    with tree["sf"]() as s:
        audits = s.execute(select(BookingAuditRow).where(
            BookingAuditRow.record_id == first.record_id)).scalars().all()
    assert len(audits) == 1


def test_rejected_booking_writes_no_audit(tree):
    book(tree["svc"], tree["t"], T["equipment_1"], "09:00", "10:00", "T16-B1")
    with pytest.raises(ContractError):
        book(tree["svc"], tree["t"], T["equipment_1"], "09:00", "10:00", "T16-B2")
    with tree["sf"]() as s:
        audits = s.execute(select(BookingAuditRow).where(
            BookingAuditRow.operation_id == "T16-B2")).scalars().all()
    assert audits == []
