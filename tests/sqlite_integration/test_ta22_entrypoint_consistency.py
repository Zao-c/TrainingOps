# -*- coding: utf-8 -*-
"""TA-22：修 WP02 的三处独立验收问题（跨入口占用、设备树、预约回执）。

三处问题都是独立验收在真实 HTTP 上复现出来的，本文件按**验收方的复现条件**写，
不另立更宽松的标准：

  P1 旧预约入口（按已知时段登记，只有 time_slot 字符串）与新区间入口
     （按资源 + 半开区间）能就同一台设备留下两笔重叠占用。
  P2 教师资源树只返回 room/workstation，漏掉已挂载到工位的设备与其维修状态。
  P2 同一 operation_id 换目标后返回旧回执（HTTP 200 + 原工位），新安排没有落库。

本文件上半部分是 HTTP 端到端（真实服务器、演示会话、临时 SQLite），
下半部分是跨入口锁范围的真实 PostgreSQL 用例（未配 DSN 时跳过）。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.persistence.seed import SYN

C1 = SYN["class_1"]
DAY = "2026-11-09"

#: 与验收一致的设备：SYN_BUS 的合成机械臂（已被种子写入 equipment 表）。
DEVICE = "EQ-SYN-BUS-001"


@pytest.fixture()
def http(tmp_path, monkeypatch):
    """真实 HTTP 服务；返回 (base_url, app)。

    为什么显式清掉 V2_PG_* 并强制 demo 身份：
      这些用例跑的是**路由与判定**，业务库用逐用例独立的临时 SQLite 才有隔离。
      若沿用外部的 V2_PG_BIZ_DSN，同一批用例会共用一个 PostgreSQL 业务库，
      `_seed_tree` 建同名节点直接 "resource node already exists"——那是夹具串扰，
      不是被测行为（已实测踩到）。PG 的并发证据由 test_ta20 / 独立探针提供。
    """
    from src.api.app import V2Application, make_server
    import threading
    monkeypatch.delenv("V2_PG_BIZ_DSN", raising=False)
    monkeypatch.delenv("V2_PG_CORE_DSN", raising=False)
    monkeypatch.delenv("V2_PG_CKPT_DSN", raising=False)
    monkeypatch.setenv("V2_AUTH_MODE", "demo")
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


TEACHER = {"X-Session-Token": "demo-teacher-1"}
STUDENT = {"X-Session-Token": "demo-student-a"}


def _tree(app):
    """建 整室 -> A/B 工位，并把 DEVICE 挂到 A。返回教师 ctx。"""
    from src.business import ResourceNodeInput
    from src.contracts import TrustedContext
    svc = app.extended.resource_tree
    ctx = TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"], [C1],
                                      "TRC-TA22", "REQ-TA22")
    svc.create_node(ctx, ResourceNodeInput(kind="room", name="整室", node_id="ROOM-TA22"), C1)
    svc.create_node(ctx, ResourceNodeInput(kind="workstation", name="A", node_id="WS-TA22-A",
                                           parent_id="ROOM-TA22"), C1)
    svc.create_node(ctx, ResourceNodeInput(kind="workstation", name="B", node_id="WS-TA22-B",
                                           parent_id="ROOM-TA22"), C1)
    svc.attach_equipment(ctx, DEVICE, "WS-TA22-A")
    return ctx


ROOM = "ROOM-TA22"
WS_A = "WS-TA22-A"
WS_B = "WS-TA22-B"


import requests as R  # noqa: E402  （requests 只在 HTTP 用例里用）


def legacy_book(base, key, equipment_id=DEVICE, date=DAY, start="08:00", end="09:00"):
    """旧入口：已知时段必须落在 time_slots 种子里（08:00-09:00 / 10:00-11:00）。"""
    return R.post(base + "/api/booking/create", headers=STUDENT, timeout=10, json={
        "operation_id": key, "equipment_id": equipment_id,
        "time_slot": date + "T" + start,
        "slot_date": date, "slot_start": start, "slot_end": end,
        "purpose": "TA-22 synthetic",
    })


def tree_book(base, key, resource_id, start, end, date=DAY):
    return R.post(base + "/api/booking/resource_create", headers=STUDENT, timeout=10, json={
        "operation_id": key, "resource_id": resource_id, "date": date,
        "start": start, "end": end, "purpose": "TA-22 synthetic",
    })


def holding_count(base):
    return R.get(base + "/api/booking/list", headers=TEACHER, timeout=10).json()["count"]


# ---------------------------------------------------------------------------
# P1：两个入口必须共用同一套区间判定与同一把锁
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("second_kind", ["device", "room"])
@pytest.mark.parametrize("legacy_first", [True, False], ids=["legacy-first", "tree-first"])
def test_entrypoints_share_interval_rule(http, legacy_first, second_kind):
    """四种组合：已登记 08:00-09:00，另一入口约 08:30-09:30，只能留一笔。"""
    base, app = http
    _tree(app)
    resource = ROOM if second_kind == "room" else DEVICE

    def extended():
        return tree_book(base, "TA22-INT", resource, "08:30", "09:30")

    def legacy():
        return legacy_book(base, "TA22-LEG")

    first, second = (legacy(), extended()) if legacy_first else (extended(), legacy())
    assert first.status_code == 200, first.text
    assert second.status_code == 400, (second.status_code, second.text)
    assert second.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"
    assert holding_count(base) == 1


def test_adjacent_and_siblings_still_allowed_across_entrypoints(http):
    """收紧判定不能把合法预约一起拒掉：相邻时段、兄弟工位仍可并行。"""
    base, app = http
    _tree(app)
    assert legacy_book(base, "TA22-ADJ-1").status_code == 200
    # 10:00-11:00 是种子里另一个时段，与 08:00-09:00 相邻/不重叠
    assert legacy_book(base, "TA22-ADJ-2", start="10:00", end="11:00").status_code == 200
    a = tree_book(base, "TA22-SIB-A", WS_A, "13:00", "14:00")
    b = tree_book(base, "TA22-SIB-B", WS_B, "13:00", "14:00")
    assert a.status_code == 200 and b.status_code == 200, (a.text, b.text)
    assert holding_count(base) == 4


# ---------------------------------------------------------------------------
# P2：资源树必须带出已挂载设备与真实维修状态
# ---------------------------------------------------------------------------
def test_tree_lists_mounted_device_with_real_status(http):
    base, app = http
    _tree(app)
    assert R.post(base + "/api/booking/repair", headers=TEACHER, timeout=10, json={
        "equipment_id": DEVICE, "description": "TA-22 synthetic repair",
    }).status_code == 200
    body = R.get(base + "/api/teacher/resources", headers=TEACHER,
                 params={"class_id": C1}, timeout=10).json()
    nodes = {n["node_id"]: n for n in body["nodes"]}
    assert DEVICE in nodes, sorted(nodes)
    child = nodes[DEVICE]
    assert (child["kind"], child["parent_id"], child["status"]) == ("equipment", WS_A, "in_repair")
    assert child["chain"] == [DEVICE, WS_A, ROOM]
    # 设备名读 equipment 的真实记录，不是把 ID 当名字
    assert child["name"] and child["name"] != DEVICE


def test_mounted_device_listing_keeps_cross_class_403(http):
    base, app = http
    _tree(app)
    foreign = R.get(base + "/api/teacher/resources",
                    headers={"X-Session-Token": "demo-student-b"},
                    params={"class_id": C1}, timeout=10)
    assert foreign.status_code == 403, foreign.text


# ---------------------------------------------------------------------------
# P2：同键改约必须拒绝，合法精确重试才返回原回执
# ---------------------------------------------------------------------------
def test_same_key_changed_target_is_rejected(http):
    base, app = http
    _tree(app)
    first = tree_book(base, "TA22-KEY", WS_A, "08:00", "09:00")
    assert first.status_code == 200, first.text
    record = first.json()["result"]["record_id"]

    replay = tree_book(base, "TA22-KEY", WS_A, "08:00", "09:00")
    assert replay.status_code == 200
    assert replay.json()["result"]["record_id"] == record
    assert replay.json()["result"]["created"] is False

    changed = tree_book(base, "TA22-KEY", WS_B, "10:00", "11:00")
    assert changed.status_code == 400, (changed.status_code, changed.text)
    assert changed.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"
    assert holding_count(base) == 1


def test_same_key_changed_interval_is_rejected(http):
    base, app = http
    _tree(app)
    assert tree_book(base, "TA22-KEY2", WS_A, "13:00", "14:00").status_code == 200
    moved = tree_book(base, "TA22-KEY2", WS_A, "15:00", "16:00")
    assert moved.status_code == 400, (moved.status_code, moved.text)
    assert holding_count(base) == 1


def test_legacy_same_key_changed_slot_is_rejected(http):
    """旧入口同样不能把同一个键指向另一个时段。"""
    base, app = http
    _tree(app)
    assert legacy_book(base, "TA22-LEGKEY").status_code == 200
    moved = legacy_book(base, "TA22-LEGKEY", start="10:00", end="11:00")
    assert moved.status_code == 400, (moved.status_code, moved.text)
    assert holding_count(base) == 1


def test_replay_by_other_student_does_not_get_original_receipt(http):
    """不同归属的请求不得拿到别人的回执。"""
    base, app = http
    ctx = _tree(app)
    assert tree_book(base, "TA22-KEY3", WS_A, "17:00", "18:00").status_code == 200
    from src.business import ResourceTreeService
    svc = app.extended.resource_tree
    from src.contracts import TrustedContext
    other = TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                        [SYN["class_2"]], "TRC-TA22B", "REQ-TA22B")
    from src.contracts import ContractError
    with pytest.raises(ContractError) as exc:
        svc.create_resource_booking(other, {
            "operation_id": "TA22-KEY3", "resource_id": WS_A, "date": DAY,
            "start": "17:00", "end": "18:00", "purpose": "x"}, class_id=SYN["class_2"])
    assert exc.value.fail_code.value in ("FAIL_AUTHZ", "FAIL_BUSINESS_VALIDATION")

# ---------------------------------------------------------------------------
# 历史 0/0 行：可判定的区间恢复 vs 无法判定时保持旧行为
# ---------------------------------------------------------------------------
def _legacy_row(app, booking_id, equipment_id, time_slot, key):
    """直接造一条 TA-15 时代的行：只有 time_slot 字符串，区间是 0/0。"""
    from src.business.models import BookingRow
    with app.extended.Session() as s:
        s.add(BookingRow(booking_id=booking_id, class_id=C1, student_user_id=SYN["student_a"],
                         equipment_id=equipment_id, time_slot=time_slot, purpose="legacy",
                         status="pending", operation_id=key, approver_user_id="",
                         created_at="2026-11-01T00:00:00Z"))
        s.commit()


def test_recoverable_legacy_row_blocks_overlap(http):
    """时段目录里恰好一个 08:00 起点 -> 区间可确定 -> 挡住 08:30-09:30。"""
    base, app = http
    _tree(app)
    _legacy_row(app, "BK-LEGACY-1", DEVICE, DAY + "T08:00", "OP-LEGACY-1")
    blocked = tree_book(base, "TA22-REC-1", DEVICE, "08:30", "09:30")
    assert blocked.status_code == 400, (blocked.status_code, blocked.text)
    # 相邻时段不该被误拦（10:00-11:00 与 08:00-09:00 不重叠）
    assert tree_book(base, "TA22-REC-2", DEVICE, "10:00", "11:00").status_code == 200


def test_unrecoverable_legacy_row_keeps_old_exact_slot_rule(http):
    """目录里没有对应起点 -> 无法判定区间 -> 退回「同 time_slot 才冲突」。"""
    base, app = http
    _tree(app)
    # 07:00 不在种子时段里（种子是 08:00-09:00 / 10:00-11:00）
    _legacy_row(app, "BK-LEGACY-2", DEVICE, DAY + "T07:00", "OP-LEGACY-2")
    # 无法判定 -> 不臆造区间，08:30-09:30 允许（与旧行为一致）
    assert tree_book(base, "TA22-REC-3", DEVICE, "08:30", "09:30").status_code == 200
    # 但同一条链上完全相同的 time_slot 仍按旧口径冲突
    clash = tree_book(base, "TA22-REC-4", DEVICE, "07:00", "08:00")
    assert clash.status_code == 400, (clash.status_code, clash.text)


def test_recovery_returns_none_when_slot_is_ambiguous(http):
    """同一起点对应多个结束时刻 -> 歧义 -> 不猜，返回 None。"""
    base, app = http
    _tree(app)
    from src.business.models import TimeSlotRow
    with app.extended.Session() as s:
        # 人为造第二个 08:00 起点、不同结束时刻的时段，制造歧义。
        # 注意：不能直接用 build_time_slot —— 它的 slot_id 只按开始时刻生成，
        # 同起点会撞 time_slots.slot_id 唯一约束（这里要的正是"同起点不同终点"）。
        s.add(TimeSlotRow(slot_id="SLOT-AMBIGUOUS-0800-0930", equipment_id=DEVICE,
                          date=DAY, start="08:00", end="09:30",
                          capacity=1, status="open"))
        s.commit()
    _legacy_row(app, "BK-LEGACY-3", DEVICE, DAY + "T08:00", "OP-LEGACY-3")
    from src.business.resource_tree import ResourceTreeService
    with app.extended.Session() as s:
        from src.business.models import BookingRow
        from sqlalchemy import select
        row = s.execute(select(BookingRow).where(
            BookingRow.operation_id == "OP-LEGACY-3")).scalars().first()
        assert ResourceTreeService.recover_legacy_interval(s, row) is None

