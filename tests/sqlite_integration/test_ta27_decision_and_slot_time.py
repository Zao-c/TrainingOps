# -*- coding: utf-8 -*-
"""TA-27：审批决定原子化 + 等价时刻档期解析。

覆盖 TA-26 验收的两处 P1：
  1. 同一待审批预约被并发批准/拒绝时，只能落一次决定、一条决定审计；
  2. `8:00` 与 `08:00` 在档期解析、封锁判定、历史审批中视为同一时刻。

并发用例在 SQLite 上验证「不会双写」；真实 PostgreSQL 的竞争在同一仓库的
`var/teaching-agent-mvp/TA-27/pg_decision_race.py` 覆盖（SQLite 写锁会把并发
退化成 FAIL_DB，掩盖状态竞态）。
"""
import threading

import pytest
from sqlalchemy import select

from src.business import (
    BookingAuditRow, BookingRow, BookingService, ResourceNodeInput, ResourceTreeService,
    SYN_BUS, TimeSlotRow, init_db, make_engine, make_session_factory, seed_business,
)
from src.business.booking_slots import resolve_interval
from src.contracts import ContractError, FailCode, TrustedContext

T = SYN_BUS
C1 = T["class_1"]
EQ = T["equipment_1"]
DAY = "2026-11-09"


def ctx(user, role):
    return TrustedContext.from_session(user, role, T["tenant"], [C1], "TRC-TA27", "REQ-TA27")


@pytest.fixture()
def env(tmp_path):
    # TA-39 返工：**必须用独立文件库，不能用 sqlite:///:memory:**。
    #
    # 为什么：make_engine() 无参时走 `:memory:` + StaticPool，而 StaticPool
    # 对每个连接请求都返回**同一个** DBAPI 连接。下面那条并发用例让两个线程
    # 同时执行"条件 UPDATE + 回滚"，共用一条连接时：
    #   * 线程 A 的 rollback 会把线程 B 正在进行的事务一起回滚；
    #   * B 随后 commit 时连接已无事务，报 "cannot rollback - no transaction
    #     is active"；
    #   * 更严重的是 B 在回滚后读到的是一个"没有表"的库视图，报
    #     "no such table: bookings"——这正是全量套件里那次偶发失败。
    # 文件库每线程一条连接，才真正检验"两个事务争同一行"的互斥语义。
    eng = make_engine("sqlite:///" + str(tmp_path / "ta27.db"))
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    with sf() as s:
        s.query(TimeSlotRow).filter(TimeSlotRow.equipment_id == EQ).delete()
        s.add_all([
            TimeSlotRow(slot_id="S-08", equipment_id=EQ, date=DAY,
                        start="08:00", end="09:00", capacity=1, status="blocked"),
            TimeSlotRow(slot_id="S-10", equipment_id=EQ, date=DAY,
                        start="10:00", end="11:00", capacity=1, status="open"),
        ])
        s.commit()
    return {"sf": sf, "b": BookingService(sf), "svc": ResourceTreeService(sf),
            "stu": ctx(T["student_a"], "student"), "tea": ctx(T["teacher"], "teacher")}


# ---------------- 1. 审批决定原子化 ----------------
def test_second_decision_on_decided_booking_is_rejected(env):
    """已决定的预约不能再被相反决定覆盖，也不追加决定审计。"""
    b = env["b"]
    out = b.create_booking(env["stu"], {"operation_id": "OP-A1", "equipment_id": EQ,
                                        "time_slot": DAY + "T10:00"}, class_id=C1)
    bid = out.record_id
    first = b.approve_booking(env["tea"], bid, decision="approved")
    assert first.status == "approved"
    with pytest.raises(ContractError) as e:
        b.approve_booking(env["tea"], bid, decision="rejected")
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert e.value.detail and e.value.detail.get("reason_code") == "booking_not_pending"
    with env["sf"]() as s:
        row = s.execute(select(BookingRow).where(BookingRow.booking_id == bid)).scalars().one()
        decisions = [a.action for a in s.execute(select(BookingAuditRow).where(
            BookingAuditRow.record_id == bid)).scalars().all()
            if a.action in ("APPROVE_BOOKING", "REJECT_BOOKING")]
    assert row.status == "approved"
    assert decisions == ["APPROVE_BOOKING"]


def test_concurrent_opposite_decisions_land_at_most_once(env):
    """并发相反决定：至多一次成功，且决定审计数与最终状态一致。"""
    b = env["b"]
    out = b.create_booking(env["stu"], {"operation_id": "OP-A2", "equipment_id": EQ,
                                        "time_slot": DAY + "T10:00"}, class_id=C1)
    bid = out.record_id
    results = []

    def decide(decision):
        try:
            r = b.approve_booking(env["tea"], bid, decision=decision)
            results.append((decision, "ok", r.status))
        except ContractError as e:
            results.append((decision, "err", e.fail_code.value))

    ts = [threading.Thread(target=decide, args=("approved",)),
          threading.Thread(target=decide, args=("rejected",))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    with env["sf"]() as s:
        row = s.execute(select(BookingRow).where(BookingRow.booking_id == bid)).scalars().one()
        decisions = [a.action for a in s.execute(select(BookingAuditRow).where(
            BookingAuditRow.record_id == bid)).scalars().all()
            if a.action in ("APPROVE_BOOKING", "REJECT_BOOKING")]
    # 绝不出现「两条相反决定」；成功次数与审计条数一致，且与最终状态一致。
    assert len(decisions) <= 1
    assert len(decisions) == len([r for r in results if r[1] == "ok"])
    if decisions:
        expected = "APPROVE_BOOKING" if row.status == "approved" else "REJECT_BOOKING"
        assert decisions == [expected]


# ---------------- 2. 等价时刻 ----------------
@pytest.mark.parametrize("key", ["2026-11-09T08:00", "2026-11-09T8:00", "2026-11-09T08:0"])
def test_resolve_interval_accepts_equivalent_forms(env, key):
    with env["sf"]() as s:
        assert resolve_interval(s, EQ, key) == (DAY, "08:00", "09:00")


def test_resolve_interval_still_returns_none_for_unknown(env):
    with env["sf"]() as s:
        assert resolve_interval(s, EQ, "2026-11-09T12:34") is None
        assert resolve_interval(s, EQ, "2026-11-10T08:00") is None


@pytest.mark.parametrize("key", ["2026-11-09T08:00", "2026-11-09T8:00"])
def test_legacy_booking_with_equivalent_key_is_blocked(env, key):
    """旧页面只提交时段键；等价写法必须同样撞上目录封锁。"""
    with pytest.raises(ContractError) as e:
        env["b"].create_booking(env["stu"], {"operation_id": "OP-B-" + key,
                                             "equipment_id": EQ, "time_slot": key},
                                class_id=C1)
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_open_slot_with_unpadded_key_still_creates(env):
    out = env["b"].create_booking(env["stu"], {"operation_id": "OP-C1", "equipment_id": EQ,
                                               "time_slot": DAY + "T10:0"}, class_id=C1)
    assert out.created


@pytest.mark.parametrize("stored", ["2026-11-09T8:00", "2026-11-09T08:00"])
def test_historical_equivalent_row_keeps_pending_on_approval(env, stored):
    """同格式历史行（0/0）审批时必须被封锁拦住，且保持 pending。"""
    bid = "BK-HIST-" + stored.split("T")[1].replace(":", "")
    with env["sf"]() as s:
        s.add(BookingRow(booking_id=bid, class_id=C1, student_user_id=T["student_a"],
                         equipment_id=EQ, time_slot=stored, purpose="历史",
                         status="pending", operation_id="OP-" + bid, approver_user_id="",
                         created_at="2026-11-09T00:00:00", start_min=0, end_min=0,
                         resource_id="", booking_date=""))
        s.commit()
    with pytest.raises(ContractError):
        env["b"].approve_booking(env["tea"], bid, decision="approved")
    with env["sf"]() as s:
        row = s.execute(select(BookingRow).where(BookingRow.booking_id == bid)).scalars().one()
    assert row.status == "pending"
