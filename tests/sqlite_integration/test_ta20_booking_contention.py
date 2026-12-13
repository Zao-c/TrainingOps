# -*- coding: utf-8 -*-
"""TA-20：真实并发下的预约互斥、合法并行与审批重验维修。

三件事必须同时成立，缺一条都不算过
--------------------------------
  1. **冲突只能成功一笔**：两个连接同时预约同一设备的重叠区间，或同时预约整室与
     其下一个工位，最终只有一笔进入占用态。
  2. **合法预约都能成功**：相邻区间（半开 [a,b) 与 [b,c)）、同房间下互不占用的
     兄弟工位，必须并行提交成功——互斥不能把并发做成串行拒绝。
  3. **审批时重验维修**：提交后、审批前资源进入检修，审批必须拒绝并给出明确原因。

为什么要「两个独立连接」而不是两个线程共用一个 session
----------------------------------------------------
  同一 session 内的两次调用天然串行，压根构造不出竞态。真正的证据来自两条独立的
  数据库连接同时行进到「判定完毕、尚未写入」那一刻。本文件用 threading.Barrier
  把双方对齐到同一起跑线，并用 --delay 的同类手段（_widen）把判定与写入之间的
  窗口拉开，让竞态**必然**发生而不是靠运气。窗口拉长不改变判定语义，只改变复现率。

双后端
------
  SQLite 部分总是运行；PostgreSQL 部分需要显式 DSN：
      V2_PG_BIZ_DSN=postgresql+psycopg://postgres@127.0.0.1:5988/postgres
  未设置时 PG 用例 skip，且**不得**被当成 SQLite 的通过证据（见报告"未执行"一节）。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    ResourceNodeInput, ResourceTreeService, SYN_BUS,
    init_db, make_engine, make_session_factory, seed_business,
)
from src.business.booking import BookingService
from src.business.models import BookingAuditRow, BookingRow, EquipmentRow
from src.business import resource_tree as RT
from src.contracts import ContractError, FailCode, TrustedContext
from tests.integration.pg_support import assert_real_postgres, pg_dsn

T = SYN_BUS
C1 = T["class_1"]
TENANT = T["tenant"]
TEACHER = T["teacher"]
STUDENT = T["student_a"]
DAY = "2026-11-09"
ROOM, WS_A, WS_B = "ROOM-TA20", "WS-TA20-A", "WS-TA20-B"
EQ = "EQ-TA20-001"


def ctx(user=STUDENT, role="student"):
    return TrustedContext.from_session(user, role, TENANT, [C1], "TRC-TA20", "REQ-TA20")


# ---------------------------------------------------------------------------
# 装配：两种后端各给一个 URL，其余流程完全相同
# ---------------------------------------------------------------------------
def _seed(url):
    eng = make_engine(url)
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    with sf() as s:
        s.add(EquipmentRow(equipment_id=EQ, class_id=C1, name="合成机械臂", status="available"))
        s.commit()
    svc = ResourceTreeService(sf)
    t = ctx(TEACHER, "teacher")
    svc.create_node(t, ResourceNodeInput(kind="room", name="整室", node_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="A", node_id=WS_A, parent_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="B", node_id=WS_B, parent_id=ROOM), C1)
    svc.attach_equipment(t, EQ, WS_A)
    eng.dispose()


@pytest.fixture()
def sqlite_url(tmp_path):
    url = "sqlite:///" + str(tmp_path / "ta20.db").replace("\\", "/")
    _seed(url)
    return url


@pytest.fixture()
def pg_url():
    """真实 PostgreSQL：每个用例一个**独立 schema**，用完 DROP SCHEMA CASCADE。

    为什么不是独立数据库：本机（受限 Windows 沙箱）里 `DROP DATABASE` 会卡在
    「could not signal for checkpoint: Operation not permitted」直到超时——TA-19
    的 pg_support 也记录了同一现象。per-database 隔离在这类环境下等于每次收尾都
    挂住。per-schema 隔离保留同样的独立性（版本表、表、索引全在 schema 内），
    而 DROP SCHEMA 不触发 checkpoint 信号，能正常收尾。

    搜索路径通过连接参数注入，因此 Alembic 迁移链、服务层与原始 SQL 看到的都是
    这一个 schema，不存在「迁移建在 public、断言查另一个 schema」的假通过。
    """
    if not pg_dsn("biz"):
        pytest.skip("V2_PG_BIZ_DSN not set: this is NOT PostgreSQL evidence")

    import psycopg

    plain = pg_dsn("biz").replace("postgresql+psycopg://", "postgresql://")
    schema = "ta20_" + uuid.uuid4().hex[:10]
    admin = psycopg.connect(plain, autocommit=True)
    admin.cursor().execute("CREATE SCHEMA " + schema)

    head, _, rest = pg_dsn("biz").partition("://")
    path, sep, query = rest.partition("?")
    host_part, _, _old = path.rpartition("/")
    url = (head + "://" + host_part + "/" + _old + "?options=-csearch_path%3D" + schema
           + ("&" + query if sep else ""))

    from src.persistence import migrate as M
    M.upgrade("business", url)
    _seed(url)
    try:
        yield url
    finally:
        try:
            admin.cursor().execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
        except Exception as exc:  # noqa: BLE001
            # 不静默：残留 schema 名必须能在输出里看到。
            sys.stderr.write("[ta20] could not drop schema " + schema + ": "
                             + str(exc)[:100] + "\n")
        finally:
            admin.close()


# ---------------------------------------------------------------------------
# 竞态工具：把「判定 -> 写入」之间的窗口拉开，让竞态必然发生
# ---------------------------------------------------------------------------
@contextmanager
def widen(seconds=0.35):
    """在冲突判定之后 sleep；返回前恢复原实现（用例失败也不会污染其他用例）。"""
    original = RT.ResourceTreeService.conflicting_bookings.__func__

    def slow(cls, *a, **kw):
        out = original(cls, *a, **kw)
        time.sleep(seconds)
        return out

    RT.ResourceTreeService.conflicting_bookings = classmethod(slow)
    try:
        yield
    finally:
        RT.ResourceTreeService.conflicting_bookings = classmethod(original)


def book(url, label, resource_id, start, end, *, svc_cls=ResourceTreeService,
         as_teacher=False, day=DAY):
    """一条独立连接上的完整预约事务（与生产路径同一套服务代码）。"""
    eng = make_engine(url)
    try:
        svc = svc_cls(make_session_factory(eng))
        out = svc.create_resource_booking(
            ctx(TEACHER, "teacher") if as_teacher else ctx(), {
                "operation_id": "OP-" + label + "-" + uuid.uuid4().hex[:8],
                "resource_id": resource_id, "date": day,
                "start": start, "end": end, "purpose": "合成争用"}, class_id=C1)
        return ("OK", out.record_id)
    except ContractError as exc:
        return (exc.fail_code.value, exc.message)
    finally:
        eng.dispose()


def race(url, jobs, *, sleep=0.35):
    """同一起跑线并发执行；返回 {label: (outcome, detail)}。"""
    barrier = threading.Barrier(len(jobs))
    box = {}

    def run(label, fn):
        eng_ready = fn  # fn 自己负责建连接
        barrier.wait()
        box[label] = eng_ready()

    with widen(sleep):
        threads = [threading.Thread(target=run, args=(label, fn)) for label, fn in jobs]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    return box


def holding_rows(url):
    eng = make_engine(url)
    try:
        with eng.connect() as conn:
            rows = conn.execute(select(
                BookingRow.resource_id, BookingRow.equipment_id,
                BookingRow.start_min, BookingRow.end_min, BookingRow.status
            ).where(BookingRow.status.in_(("pending", "approved", "in_use", "completed")))).all()
    finally:
        eng.dispose()
    return [tuple(r) for r in rows]


# ---------------------------------------------------------------------------
# 验收点 1：冲突只能成功一笔
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("backend", ["sqlite", "pg"])
def test_conflicting_device_bookings_only_one_survives(backend, request):
    url = request.getfixturevalue("sqlite_url" if backend == "sqlite" else "pg_url")
    if backend == "pg":
        set_real = True
    box = race(url, [
        ("A", lambda: book(url, "A", EQ, "09:00", "10:00")),
        ("B", lambda: book(url, "B", EQ, "09:30", "10:30")),
    ])
    ok = [k for k, v in box.items() if v[0] == "OK"]
    assert len(ok) == 1, "exactly one overlapping booking may commit, got " + str(box)
    loser = "B" if ok[0] == "A" else "A"
    assert box[loser][0] == FailCode.FAIL_BUSINESS_VALIDATION.value
    assert "conflict" in box[loser][1]
    # 数据库里确实只有一条
    assert len(holding_rows(url)) == 1


@pytest.mark.parametrize("backend", ["sqlite", "pg"])
def test_whole_room_vs_its_workstation_only_one_survives(backend, request):
    url = request.getfixturevalue("sqlite_url" if backend == "sqlite" else "pg_url")
    box = race(url, [
        ("ROOM", lambda: book(url, "ROOM", ROOM, "13:00", "14:00")),
        ("WS", lambda: book(url, "WS", WS_A, "13:15", "13:45")),
    ])
    ok = [k for k, v in box.items() if v[0] == "OK"]
    assert len(ok) == 1, "room and its own workstation must not both commit: " + str(box)
    assert len(holding_rows(url)) == 1


def test_many_contenders_against_one_slot(sqlite_url):
    """四个连接抢同一时段：恰 1 成功，其余全部是业务冲突（不是 500 / FAIL_DB）。"""
    url = sqlite_url
    jobs = [("C%d" % i, (lambda i=i: book(url, "C%d" % i, EQ, "11:00", "12:00")))
            for i in range(4)]
    box = race(url, jobs)
    ok = [k for k, v in box.items() if v[0] == "OK"]
    assert len(ok) == 1, box
    assert all(v[0] == FailCode.FAIL_BUSINESS_VALIDATION.value
               for k, v in box.items() if k not in ok), box
    assert len(holding_rows(url)) == 1


# ---------------------------------------------------------------------------
# 验收点 2：合法预约都能成功
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("backend", ["sqlite", "pg"])
def test_adjacent_intervals_both_commit(backend, request):
    url = request.getfixturevalue("sqlite_url" if backend == "sqlite" else "pg_url")
    box = race(url, [
        ("early", lambda: book(url, "early", ROOM, "15:00", "16:00")),
        ("late", lambda: book(url, "late", ROOM, "16:00", "17:00")),
    ])
    assert [v[0] for v in box.values()] == ["OK", "OK"], box
    assert len(holding_rows(url)) == 2


@pytest.mark.parametrize("backend", ["sqlite", "pg"])
def test_sibling_workstations_commit_in_parallel(backend, request):
    url = request.getfixturevalue("sqlite_url" if backend == "sqlite" else "pg_url")
    box = race(url, [
        ("A", lambda: book(url, "A", WS_A, "17:00", "18:00")),
        ("B", lambda: book(url, "B", WS_B, "17:00", "18:00")),
    ])
    assert [v[0] for v in box.values()] == ["OK", "OK"], \
        "sibling workstations share an ancestor but must not conflict: " + str(box)
    assert len(holding_rows(url)) == 2


def test_legacy_path_and_resource_path_cannot_both_take_the_same_equipment_slot():
    """旧口径入口与新区间入口对同一设备同一时段互撞：只能成功一笔。

    TA-20 之前两个入口各查各的：资源树路径会跳过「没有区间」的旧行，
    因此同一台设备的 09:00 时段能被两个入口各约一次。
    """
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    with sf() as s:
        s.add(EquipmentRow(equipment_id=EQ, class_id=C1, name="合成机械臂", status="available"))
        s.commit()

    legacy = BookingService(sf)
    tree = ResourceTreeService(sf)
    out = legacy.create_booking(ctx(), {
        "operation_id": "OP-LEGACY-1", "equipment_id": EQ,
        "time_slot": DAY + "T09:00", "purpose": "旧口径"}, class_id=C1)
    assert out.created

    # 同一设备、同一开始时刻，走新入口：必须被拦下。
    with pytest.raises(ContractError) as exc:
        tree.create_resource_booking(ctx(), {
            "operation_id": "OP-TREE-1", "resource_id": EQ, "date": DAY,
            "start": "09:00", "end": "10:00", "purpose": "新口径"}, class_id=C1)
    assert exc.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert "conflict" in exc.value.message


# ---------------------------------------------------------------------------
# 验收点 3：审批时重新检查维修状态
# ---------------------------------------------------------------------------
def test_approval_refused_when_equipment_enters_repair(tmp_path):
    url = "sqlite:///" + str(tmp_path / "repair.db").replace("\\", "/")
    _seed(url)
    eng = make_engine(url)
    svc = ResourceTreeService(make_session_factory(eng))
    bs = BookingService(make_session_factory(eng))

    out = svc.create_resource_booking(ctx(), {
        "operation_id": "OP-REPAIR-1", "resource_id": EQ, "date": DAY,
        "start": "08:00", "end": "09:00", "purpose": "审批前报修"}, class_id=C1)
    assert out.created

    # 提交之后、审批之前：教师报修（设备 -> in_repair）
    bs.report_repair(ctx(TEACHER, "teacher"), {"equipment_id": EQ, "description": "合成故障"})

    with pytest.raises(ContractError) as exc:
        bs.approve_booking(ctx(TEACHER, "teacher"), out.record_id, "approved")
    err = exc.value
    assert err.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    # 明确原因：可被程序判读的 reason_code + 涉及资源 + 实际状态
    assert err.detail["reason_code"] == "resource_in_maintenance"
    assert err.detail["resource_id"] == EQ
    assert err.detail["resource_status"] == "in_repair"
    assert "in_repair" in err.message

    # 预约保持 pending（不能被"半批准"），且没有写审批审计
    detail = bs.booking_detail(ctx(TEACHER, "teacher"), out.record_id)
    assert detail["status"] == "pending"
    audits = bs.list_audits(ctx(TEACHER, "teacher"), out.record_id)
    assert not any(a["action"] == "APPROVE_BOOKING" for a in audits)
    # 但「拒绝原因」必须**落库**：事后能从审计链读出这次拒绝发生过。
    refused = [a for a in audits if a["action"] == "APPROVE_REFUSED_MAINTENANCE"]
    assert len(refused) == 1, "refusal reason must be persisted, got " + str(audits)
    eng.dispose()


def test_approval_refused_when_parent_room_enters_repair(tmp_path):
    """祖先状态传导：预约的是工位，整室进入检修，审批同样拒绝。"""
    url = "sqlite:///" + str(tmp_path / "roomrepair.db").replace("\\", "/")
    _seed(url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    tree = ResourceTreeService(sf)
    bs = BookingService(sf)

    out = tree.create_resource_booking(ctx(), {
        "operation_id": "OP-REPAIR-2", "resource_id": WS_A, "date": DAY,
        "start": "10:00", "end": "11:00", "purpose": "整室检修"}, class_id=C1)
    tree.set_resource_status(ctx(TEACHER, "teacher"), ROOM, "in_repair")

    with pytest.raises(ContractError) as exc:
        bs.approve_booking(ctx(TEACHER, "teacher"), out.record_id, "approved")
    assert exc.value.detail["reason_code"] == "resource_in_maintenance"
    assert bs.booking_detail(ctx(TEACHER, "teacher"), out.record_id)["status"] == "pending"
    eng.dispose()


def test_approval_still_works_after_repair_closed(tmp_path):
    """维修关闭后可以正常批准：拒绝不是永久性的死路。"""
    url = "sqlite:///" + str(tmp_path / "closed.db").replace("\\", "/")
    _seed(url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    tree = ResourceTreeService(sf)
    bs = BookingService(sf)

    out = tree.create_resource_booking(ctx(), {
        "operation_id": "OP-REPAIR-3", "resource_id": EQ, "date": DAY,
        "start": "12:00", "end": "13:00", "purpose": "修好后审批"}, class_id=C1)
    ticket = bs.report_repair(ctx(TEACHER, "teacher"),
                              {"equipment_id": EQ, "description": "合成故障"})
    with pytest.raises(ContractError):
        bs.approve_booking(ctx(TEACHER, "teacher"), out.record_id, "approved")
    bs.close_repair(ctx(TEACHER, "teacher"), ticket.record_id)
    ok = bs.approve_booking(ctx(TEACHER, "teacher"), out.record_id, "approved")
    assert ok.status == "approved"
    eng.dispose()


def test_approval_races_repair_and_never_approves_a_broken_resource(tmp_path):
    """审批与报修同时发生：无论谁先，批准都不能落在「设备已进检修」之后。

    设备最终都会进入检修。用 SQLite 单写事务的审计自增 ID 判断先后，
    避免把先批准、随后报修误判为检修期间批准。
    """
    url = "sqlite:///" + str(tmp_path / "race.db").replace("\\", "/")
    _seed(url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    tree = ResourceTreeService(sf)
    bs = BookingService(sf)

    barrier = threading.Barrier(2)
    result = {}

    def approve():
        barrier.wait()
        try:
            result["approve"] = bs.approve_booking(
                ctx(TEACHER, "teacher"), out.record_id, "approved").status
        except ContractError as exc:
            result["approve"] = exc.fail_code.value

    def repair():
        barrier.wait()
        try:
            ticket = bs.report_repair(ctx(TEACHER, "teacher"),
                                      {"equipment_id": EQ, "description": "并发报修"})
            result["ticket"] = ticket.record_id
            result["repair"] = "ok"
        except ContractError as exc:
            result["repair"] = exc.fail_code.value

    out = tree.create_resource_booking(ctx(), {
        "operation_id": "OP-RACE-1", "resource_id": EQ, "date": DAY,
        "start": "16:00", "end": "17:00", "purpose": "审批与报修并发"}, class_id=C1)
    threads = [threading.Thread(target=approve), threading.Thread(target=repair)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    final_status = bs.booking_detail(ctx(TEACHER, "teacher"), out.record_id)["status"]
    equipment = bs.equipment_status(EQ)
    assert result["repair"] == "ok"
    assert equipment == "in_repair"
    with sf() as session:
        actions = session.scalars(
            select(BookingAuditRow.action)
            .where(BookingAuditRow.record_id.in_([out.record_id, result["ticket"]]),
                   BookingAuditRow.action.in_(["OPEN_REPAIR_TICKET", "APPROVE_BOOKING",
                                               "APPROVE_REFUSED_MAINTENANCE"]))
            .order_by(BookingAuditRow.id)
        ).all()
    if final_status == "approved":
        assert result["approve"] == "approved"
        assert actions == ["APPROVE_BOOKING", "OPEN_REPAIR_TICKET"]
    else:
        assert final_status == "pending"
        assert result["approve"] == FailCode.FAIL_BUSINESS_VALIDATION.value
        assert actions == ["OPEN_REPAIR_TICKET", "APPROVE_REFUSED_MAINTENANCE"]
    eng.dispose()


def test_reject_is_still_allowed_during_repair(tmp_path):
    """检修期间教师仍可拒绝：拒绝不改变占用，是唯一的处理动作。"""
    url = "sqlite:///" + str(tmp_path / "reject.db").replace("\\", "/")
    _seed(url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    tree = ResourceTreeService(sf)
    bs = BookingService(sf)
    out = tree.create_resource_booking(ctx(), {
        "operation_id": "OP-REPAIR-4", "resource_id": EQ, "date": DAY,
        "start": "14:00", "end": "15:00", "purpose": "检修中拒绝"}, class_id=C1)
    bs.report_repair(ctx(TEACHER, "teacher"), {"equipment_id": EQ, "description": "合成故障"})
    assert bs.approve_booking(ctx(TEACHER, "teacher"), out.record_id, "rejected").status == "rejected"
    eng.dispose()
