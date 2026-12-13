# -*- coding: utf-8 -*-
"""TA-15 / WP02：资源树（房间 → 工位 → 设备）与半开区间冲突。

覆盖验收条件：
  1. 父先占子：整室被占用后，其中工位与设备不可再约；
  2. 子占父：设备被占用后，父工位与父房间不可再约；
  3. 同设备部分重叠冲突；
  4. 相邻区间不冲突（半开区间 [start, end)）；
  5. 互不占用的兄弟资源可同时使用；
  6. 历史单设备预约（无区间）仍然兼容，不被新口径误判。

另覆盖：跨班越权 FAIL_AUTHZ、资源维护态拒绝、operation_id 幂等、
空区间/倒置区间拒绝。

全部 100% 合成/模拟资源；SQLite 真实事务，非 mock。
人机安全边界：只操作模拟教学资源，不驱动真实硬件。
"""
import pytest
from sqlalchemy import select

from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.business import (
    Base, BookingRow, BookingService, EquipmentRow, ResourceNodeInput,
    ResourceNodeRow, ResourceTreeService, SYN_BUS, init_db, make_engine,
    make_session_factory, overlap, seed_business,
)

TENANT = SYN_BUS["tenant"]
C1 = SYN_BUS["class_1"]
C2 = SYN_BUS["class_2"]
STU_A = SYN_BUS["student_a"]
TEACH = SYN_BUS["teacher"]
EQ1 = SYN_BUS["equipment_1"]
EQ2 = SYN_BUS["equipment_2"]
EQ3 = SYN_BUS["equipment_3"]
ROOM = "ROOM-SYN-A"
WS_A = "WS-SYN-A-1"
WS_B = "WS-SYN-A-2"


def ctx(user=STU_A, role="student", classes=(C1,), trc="TRC-TA15"):
    return TrustedContext.from_session(user, role, TENANT, list(classes), trc, "REQ-TA15")


def teacher_c1():
    return ctx(TEACH, "teacher", (C1,))


@pytest.fixture()
def tree():
    """一个房间、两个工位；EQ1 挂 WS_A，EQ2 挂 WS_B；EQ3 属 C2。"""
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    svc = ResourceTreeService(sf)
    t = teacher_c1()
    svc.create_node(t, ResourceNodeInput(kind="room", name="合成整室-A", node_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="合成工位-A1",
                                        node_id=WS_A, parent_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="合成工位-A2",
                                        node_id=WS_B, parent_id=ROOM), C1)
    svc.attach_equipment(t, EQ1, WS_A)
    svc.attach_equipment(t, EQ2, WS_B)
    return {"svc": svc, "sf": sf, "eng": eng, "t": t}


def book(svc, t, resource_id, start, end, op, date="2026-11-09"):
    return svc.create_resource_booking(t, {
        "operation_id": op, "resource_id": resource_id, "date": date,
        "start": start, "end": end, "purpose": "合成用途"},
        class_id=C1)


def avail(svc, t, resource_id, start, end, date="2026-11-09"):
    return svc.check_availability(t, resource_id, date, start, end)


# ---------------- 半开区间语义 ----------------
def test_half_open_interval_adjacent_is_not_conflict():
    """[09:00,10:00) 与 [10:00,11:00) 相邻，不重叠。"""
    assert overlap(540, 600, 600, 660) is False
    assert overlap(540, 600, 540, 600) is True
    assert overlap(540, 600, 570, 630) is True   # 部分重叠
    assert overlap(540, 660, 570, 600) is True   # 包含


def test_empty_and_inverted_interval_rejected(tree):
    with pytest.raises(ContractError) as e:
        avail(tree["svc"], tree["t"], ROOM, "10:00", "10:00")
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    with pytest.raises(ContractError) as e2:
        avail(tree["svc"], tree["t"], ROOM, "11:00", "10:00")
    assert e2.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


# ---------------- 1) 父先占子 ----------------
def test_parent_booking_blocks_descendant_equipment(tree):
    """整室被占用后，其中工位与设备都不可再约。"""
    book(tree["svc"], tree["t"], ROOM, "09:00", "10:00", "OP-TA15-P1")
    r_ws = avail(tree["svc"], tree["t"], WS_A, "09:00", "10:00")
    r_eq = avail(tree["svc"], tree["t"], EQ1, "09:30", "09:45")
    assert r_ws["available"] is False and r_ws["reason"] == "resource_conflict"
    assert r_eq["available"] is False and r_eq["reason"] == "resource_conflict"
    # 房间已占用时，另一时段仍可用
    assert avail(tree["svc"], tree["t"], WS_A, "10:00", "11:00")["available"] is True


# ---------------- 2) 子占父 ----------------
def test_child_booking_blocks_ancestors(tree):
    """设备被占用后，父工位与父房间不可再约。"""
    book(tree["svc"], tree["t"], EQ1, "09:00", "10:00", "OP-TA15-C1")
    assert avail(tree["svc"], tree["t"], WS_A, "09:00", "10:00")["available"] is False
    assert avail(tree["svc"], tree["t"], ROOM, "09:30", "10:30")["available"] is False
    assert avail(tree["svc"], tree["t"], ROOM, "10:00", "11:00")["available"] is True


# ---------------- 3) 同设备部分重叠 ----------------
def test_same_equipment_partial_overlap_conflicts(tree):
    book(tree["svc"], tree["t"], EQ1, "09:00", "10:00", "OP-TA15-O1")
    assert avail(tree["svc"], tree["t"], EQ1, "09:30", "10:30")["available"] is False
    with pytest.raises(ContractError) as e:
        book(tree["svc"], tree["t"], EQ1, "09:30", "10:30", "OP-TA15-O2")
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


# ---------------- 4) 相邻不冲突 ----------------
def test_adjacent_bookings_do_not_conflict(tree):
    book(tree["svc"], tree["t"], EQ1, "09:00", "10:00", "OP-TA15-A1")
    assert avail(tree["svc"], tree["t"], EQ1, "10:00", "11:00")["available"] is True
    out = book(tree["svc"], tree["t"], EQ1, "10:00", "11:00", "OP-TA15-A2")
    assert out.created is True


# ---------------- 5) 兄弟资源互不占用 ----------------
def test_sibling_equipment_do_not_conflict(tree):
    """同一房间下的两个工位/设备可以同时使用（子树交集是错的口径）。"""
    book(tree["svc"], tree["t"], EQ1, "09:00", "10:00", "OP-TA15-S1")
    # EQ1 所在的 WS_A 因「工位内有设备在使用」而不可整块约；这是上卷冲突，不是兄弟冲突。
    assert avail(tree["svc"], tree["t"], WS_A, "09:00", "10:00")["available"] is False
    # 兄弟工位 WS_B 与其设备 EQ2 不受影响，可同时使用。
    assert avail(tree["svc"], tree["t"], EQ2, "09:00", "10:00")["available"] is True
    assert avail(tree["svc"], tree["t"], WS_B, "09:00", "10:00")["available"] is True
    book(tree["svc"], tree["t"], WS_B, "09:00", "10:00", "OP-TA15-S2")
    # 反向亦然：WS_B 被整块占用后，WS_A 仍空闲（其设备 EQ1 已约，故 EQ2 是干净对照）。
    assert avail(tree["svc"], tree["t"], WS_A, "10:00", "11:00")["available"] is True


# ---------------- 6) 历史单设备预约兼容 ----------------
def test_legacy_booking_without_interval_still_compatible(tree):
    """旧口径预约（无区间、只有 time_slot）不参与区间判定，也不被误判。"""
    legacy = {"operation_id": "OP-TA15-LEGACY", "equipment_id": EQ1,
              "time_slot": "2026-11-09T08:00", "purpose": "旧数据"}
    BookingService(tree["sf"]).create_booking(tree["t"], legacy, class_id=C1)
    # 旧行 start/end 为 0/0，按旧口径不进入区间冲突
    r = avail(tree["svc"], tree["t"], EQ1, "09:00", "10:00")
    assert r["available"] is True
    # 旧行仍受 uq_booking_hold 保护：同一 time_slot 再约会被拒
    with pytest.raises(ContractError) as e:
        BookingService(tree["sf"]).create_booking(tree["t"], {
            "operation_id": "OP-TA15-LEGACY-2", "equipment_id": EQ1,
            "time_slot": "2026-11-09T08:00"}, class_id=C1)
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_legacy_rows_survive_migration_shape(tree):
    """新增列对历史行是加法：旧行的 time_slot 与 status 原样保留。

    TA-23 变更：`2026-11-09T10:00` 在时段目录里能**唯一**识别为 10:00-11:00，
    因此现在会登记真实区间（600, 660）——这是 P1 修复的既定行为，不再是 0/0。
    目录**无法**识别的时段键仍保持 0/0 与 resource_id=''，见下一个用例。
    """
    BookingService(tree["sf"]).create_booking(tree["t"], {
        "operation_id": "OP-TA15-LEGACY-3", "equipment_id": EQ2,
        "time_slot": "2026-11-09T10:00"}, class_id=C1)
    with tree["sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.operation_id == "OP-TA15-LEGACY-3")).scalars().first()
        assert row.time_slot == "2026-11-09T10:00"
        assert (row.start_min, row.end_min) == (600, 660)
        assert row.resource_id == EQ2


def test_legacy_row_without_catalog_entry_keeps_unknown_interval(tree):
    """目录无法识别的时段键：区间保持 0/0，resource_id 留空（旧语义不变）。"""
    BookingService(tree["sf"]).create_booking(tree["t"], {
        "operation_id": "OP-TA23-NOCAT", "equipment_id": EQ2,
        "time_slot": "2026-11-09T07:00"}, class_id=C1)
    with tree["sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.operation_id == "OP-TA23-NOCAT")).scalars().first()
        assert (row.start_min, row.end_min) == (0, 0)
        assert row.resource_id == ""


# ---------------- 维护态与权限 ----------------
def test_maintenance_on_parent_blocks_whole_branch(tree):
    tree["svc"].set_resource_status(tree["t"], ROOM, "in_repair")
    for rid in (ROOM, WS_A, EQ1):
        r = avail(tree["svc"], tree["t"], rid, "09:00", "10:00")
        assert r["available"] is False
        assert r["reason"] == "resource_in_maintenance"


def test_cross_class_resource_is_rejected(tree):
    """C2 的设备对 C1 身份不可见，也不能被预约。"""
    with pytest.raises(ContractError) as e:
        avail(tree["svc"], tree["t"], EQ3, "09:00", "10:00")
    assert e.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as e2:
        book(tree["svc"], tree["t"], EQ3, "09:00", "10:00", "OP-TA15-X1")
    assert e2.value.fail_code is FailCode.FAIL_AUTHZ


def test_student_cannot_create_tree_node(tree):
    with pytest.raises(ContractError) as e:
        tree["svc"].create_node(ctx(), ResourceNodeInput(kind="room", name="学生建的"), C1)
    assert e.value.fail_code is FailCode.FAIL_AUTHZ


def test_workstation_requires_parent_room(tree):
    with pytest.raises(ContractError) as e:
        tree["svc"].create_node(tree["t"], ResourceNodeInput(
            kind="workstation", name="无父工位"), C1)
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


# ---------------- 幂等 ----------------
def test_resource_booking_is_idempotent(tree):
    first = book(tree["svc"], tree["t"], EQ1, "09:00", "10:00", "OP-TA15-IDEM")
    again = book(tree["svc"], tree["t"], EQ1, "09:00", "10:00", "OP-TA15-IDEM")
    assert first.created is True and again.created is False
    assert first.record_id == again.record_id


def test_ancestor_chain_reports_three_levels(tree):
    with tree["sf"]() as s:
        chain = ResourceTreeService.ancestor_chain(s, EQ1)
    # 设备不在 resource_nodes 中，但由已挂载工位合成虚拟节点，因此三层齐全。
    assert chain == [EQ1, WS_A, ROOM]
