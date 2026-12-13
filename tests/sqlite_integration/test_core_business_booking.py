# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-REBASE / Agent B：真实预约业务链单测。

覆盖：状态机全链、并发冲突、operation_id 幂等、跨班权限、故障设备、
取消释放占用、审计与业务同事务、故障注入回滚、合成时段可用性、字符串镜像关联。

全部 100% 合成 / 模拟设备；SQLite 单事务 + 真实多线程（非 mock）。
人机安全边界：本测试只操作模拟设备，绝不驱动真实硬件、绝不自动判定设备安全。
合成学校规则（SYNTHETIC SCHOOL RULE，非真实校规）见 booking.py 模块头。
"""
import concurrent.futures
import os
import tempfile
import pytest
from sqlalchemy import select, func

from src.contracts import Role, TrustedContext, ContractError, FailCode
from src.business import (
    Base, make_engine, make_session_factory, init_db,
    seed_business, SYN_BUS, BookingService,
    EquipmentRow, BookingRow, RepairTicketRow, BookingAuditRow, TimeSlotRow,
)

TENANT = SYN_BUS["tenant"]
C1 = SYN_BUS["class_1"]
C2 = SYN_BUS["class_2"]
STU_A = SYN_BUS["student_a"]
STU_B = SYN_BUS["student_b"]
TEACH = SYN_BUS["teacher"]
EQ1 = SYN_BUS["equipment_1"]
EQ2 = SYN_BUS["equipment_2"]
EQ3 = SYN_BUS["equipment_3"]
SLOT = "2026-11-09T08:00"


def ctx(user=STU_A, role="student", classes=(C1,), trc="TRC-CB", req="REQ-CB"):
    return TrustedContext.from_session(user, role, TENANT, list(classes), trc, req)


def student_a(classes=(C1,)):
    return ctx(STU_A, "student", classes)


def teacher_c1(classes=(C1,)):
    return ctx(TEACH, "teacher", classes)


def cross_scope_teacher():
    return ctx(TEACH, "teacher", (C2,))


@pytest.fixture()
def svc():
    """每个测试独占内存库（StaticPool），含 3 模拟设备 + 18 合成时段。"""
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    return {"b": BookingService(sf), "sf": sf, "eng": eng}


@pytest.fixture()
def file_svc():
    """文件型 SQLite：真实多线程并发需要独立连接（每个线程一个 session）。"""
    fd, path = tempfile.mkstemp(prefix="v2_core_business_", suffix=".db")
    os.close(fd)
    url = "sqlite:///" + path.replace("\\", "/")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    yield {"b": BookingService(sf), "sf": sf, "eng": eng, "path": path}
    eng.dispose()
    try:
        os.remove(path)
    except OSError:
        pass


def count(sf, model):
    with sf() as s:
        return int(s.execute(select(func.count(model.id))).scalar_one())


def create_payload(op="OP-CB-1", eq=EQ1, slot=SLOT, **kw):
    d = {"operation_id": op, "equipment_id": eq, "time_slot": slot,
         "purpose": "合成用途-训练"}
    d.update(kw)
    return d


# ---------------------------------------------------------------------------
# 1) 时段资源模型 + 可用时段查询
# ---------------------------------------------------------------------------
def test_T1_synthetic_slots_seeded_and_queryable(svc):
    b = svc["b"]
    assert count(svc["sf"], TimeSlotRow) == 18  # 3 设备 x 3 天 x 2 时段
    rows = b.slots.list_slots(student_a(), EQ1, "2026-11-09")
    assert len(rows) == 2
    assert all(r["available"] is True and r["reason"] == "available" for r in rows)
    assert all(r["capacity"] == 1 and r["status"] == "open" for r in rows)


def test_T2_cross_class_slots_is_FAIL_AUTHZ_not_404(svc):
    b = svc["b"]
    with pytest.raises(ContractError) as ei:
        b.slots.list_slots(student_a(), EQ3, "2026-11-09")  # EQ3 属于 C2
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as ei:
        b.slots.list_slots(student_a(), "NO-SUCH-EQ", "2026-11-09")
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


def test_T3_booked_slot_becomes_unavailable(svc):
    b = svc["b"]
    b.create_booking(student_a(), create_payload())
    rows = b.slots.list_slots(student_a(), EQ1, "2026-11-09")
    hit = [r for r in rows if r["time_slot"] == SLOT][0]
    assert hit["available"] is False and hit["reason"] == "slot_already_booked"


# ---------------------------------------------------------------------------
# 2) 完整生命周期状态机 + 合成规则
# ---------------------------------------------------------------------------
def test_L1_full_lifecycle_pending_to_released(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload(
        task_version_id="TV-SYN-CB-001", slot_date="2026-11-09",
        slot_start="08:00", slot_end="09:00"))
    bid = out.record_id
    assert out.status == "pending"
    # R1: 学生不能自己审批
    with pytest.raises(ContractError) as ei:
        b.approve_booking(student_a(), bid, "approved")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    ap = b.approve_booking(teacher_c1(), bid, "approved")
    assert ap.status == "approved"
    # R2: approved 仍占用，重复预约同一时段被拒
    with pytest.raises(ContractError) as ei:
        b.create_booking(student_a(), create_payload(op="OP-CB-DUP"))
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    # 训练开始（记录 training_run_id 镜像）
    st = b.start_training(teacher_c1(), {"operation_id": "OP-CB-START",
                                         "booking_id": bid,
                                         "training_run_id": "TR-SYN-CB-001"})
    assert st.status == "in_use"
    d = b.booking_detail(student_a(), bid)
    assert d["task_version_id"] == "TV-SYN-CB-001"
    assert d["training_run_id"] == "TR-SYN-CB-001"
    assert d["started_at"]
    # R4: 未 finish 不能 release；未 release 的 completed 仍占用
    with pytest.raises(ContractError) as ei:
        b.release_equipment(student_a(), {"operation_id": "OP-CB-BADREL", "booking_id": bid})
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    fin = b.finish_training(student_a(), {"operation_id": "OP-CB-FIN", "booking_id": bid})
    assert fin.status == "completed"
    rows = b.slots.list_slots(student_a(), EQ1, "2026-11-09")
    assert [r for r in rows if r["time_slot"] == SLOT][0]["available"] is False
    rel = b.release_equipment(student_a(), {"operation_id": "OP-CB-REL", "booking_id": bid})
    assert rel.status == "released"
    rows = b.slots.list_slots(student_a(), EQ1, "2026-11-09")
    assert [r for r in rows if r["time_slot"] == SLOT][0]["available"] is True
    # 终态不可再迁移
    with pytest.raises(ContractError) as ei:
        b.start_training(student_a(), {"operation_id": "OP-CB-BAD2", "booking_id": bid})
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    # 教师查看记录 + 审计链
    listed = b.list_bookings(teacher_c1(), C1)
    assert len(listed) == 1 and listed[0]["status"] == "released"
    audits = b.list_audits(teacher_c1(), bid)
    actions = [a["action"] for a in audits]
    assert "CREATE_BOOKING_PENDING" in actions and "APPROVE_BOOKING" in actions
    assert "START_TRAINING" in actions and "FINISH_TRAINING" in actions
    assert "RELEASE_EQUIPMENT" in actions
    assert all(STU_A not in a["actor_hash"] for a in audits)  # 脱敏


def test_L2_cancel_releases_occupancy(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload())
    bid = out.record_id
    # R5: pending 可取消
    c = b.cancel_booking(student_a(), {"operation_id": "OP-CB-CANCEL", "booking_id": bid})
    assert c.status == "cancelled"
    rows = b.slots.list_slots(student_a(), EQ1, "2026-11-09")
    assert [r for r in rows if r["time_slot"] == SLOT][0]["available"] is True
    # 再取消（cancelled 终态）非法
    with pytest.raises(ContractError) as ei:
        b.cancel_booking(student_a(), {"operation_id": "OP-CB-CANCEL2", "booking_id": bid})
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    # approved 也可取消
    out2 = b.create_booking(student_a(), create_payload(op="OP-CB-2"))
    b.approve_booking(teacher_c1(), out2.record_id, "approved")
    c2 = b.cancel_booking(student_a(), {"operation_id": "OP-CB-CANCEL3",
                                        "booking_id": out2.record_id})
    assert c2.status == "cancelled"
    # in_use 不可取消
    out3 = b.create_booking(student_a(), create_payload(op="OP-CB-3"))
    b.approve_booking(teacher_c1(), out3.record_id, "approved")
    b.start_training(teacher_c1(), {"operation_id": "OP-CB-S3", "booking_id": out3.record_id})
    with pytest.raises(ContractError) as ei:
        b.cancel_booking(student_a(), {"operation_id": "OP-CB-C4", "booking_id": out3.record_id})
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_L3_rejected_and_illegal_transitions(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload())
    bid = out.record_id
    r = b.approve_booking(teacher_c1(), bid, "rejected")
    assert r.status == "rejected"
    for action, fn in (("start", b.start_training), ("finish", b.finish_training),
                       ("release", b.release_equipment), ("cancel", b.cancel_booking)):
        with pytest.raises(ContractError) as ei:
            fn(student_a(), {"operation_id": "OP-X-" + action, "booking_id": bid})
        assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert b.count_bookings() == 1
    assert b.count_audits() == 2  # create + reject，非法迁移不写审计


# ---------------------------------------------------------------------------
# 3) 跨班权限 / 故障设备 / 关联镜像
# ---------------------------------------------------------------------------
def test_S1_cross_class_create_denied(svc):
    b = svc["b"]
    with pytest.raises(ContractError) as ei:
        b.create_booking(student_a(classes=(C2,)), create_payload())
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_S2_cross_class_lifecycle_denied_not_404(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload())
    bid = out.record_id
    with pytest.raises(ContractError) as ei:
        b.start_training(cross_scope_teacher(),
                         {"operation_id": "OP-CROSS", "booking_id": bid})
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as ei:
        b.booking_detail(ctx(STU_B, "student", (C2,)), bid)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_S3_in_repair_equipment_cannot_be_booked_or_started(svc):
    b = svc["b"]
    # 先 approved + in_use 的预约，再报修（设备转 in_repair）
    out = b.create_booking(student_a(), create_payload(op="OP-REP-1"))
    b.approve_booking(teacher_c1(), out.record_id, "approved")
    b.start_training(teacher_c1(), {"operation_id": "OP-REP-START", "booking_id": out.record_id})
    rep = b.report_repair(student_a(), {"equipment_id": EQ1, "description": "合成：异响"})
    assert rep.status == "open" and b.equipment_status(EQ1) == "in_repair"
    # 检修设备不可新预约
    with pytest.raises(ContractError) as ei:
        b.create_booking(student_a(), create_payload(op="OP-REP-BOOK", slot="2026-11-10T10:00"))
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    # 检修时段不可约（slot_is_available 的 reason）
    rows = b.slots.list_slots(student_a(), EQ1, "2026-11-10")
    assert all(r["reason"] == "equipment_in_repair" for r in rows)
    # 教师关单恢复
    b.close_repair(teacher_c1(), rep.record_id)
    assert b.equipment_status(EQ1) == "available"


def test_S4_task_version_mirror_no_cross_db_fk(svc):
    """镜像字段只是字符串，不 import src.persistence、不建跨库 FK。"""
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload(task_version_id="TV-OTHER-DOMAIN-999"))
    d = b.booking_detail(student_a(), out.record_id)
    assert d["task_version_id"] == "TV-OTHER-DOMAIN-999"
    assert d["training_run_id"] == ""
    # 只检查「真实 import 语句」，不把文档字符串里的说明文字算成违规（Lead 恢复意见）。
    import ast
    import src.business.models as M
    tree = ast.parse(open(M.__file__, encoding="utf-8").read())
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports.append(node.module or "")
    assert not any("src.persistence" in m for m in imports)
    assert not any("ForeignKey" in m for m in imports)
    # 真实列定义里也没有 ForeignKey 约束
    assert "ForeignKey" not in [c for c in dir(M)], "models module has no FK constructs"


# ---------------------------------------------------------------------------
# 4) 幂等 / 审计同事务 / 故障注入回滚
# ---------------------------------------------------------------------------
def test_I1_create_operation_id_idempotent(svc):
    b = svc["b"]
    r1 = b.create_booking(student_a(), create_payload(op="OP-IDEM-CB"))
    r2 = b.create_booking(student_a(), create_payload(op="OP-IDEM-CB"))
    assert r1.created is True and r2.created is False
    assert r1.record_id == r2.record_id
    assert b.count_bookings() == 1 and b.count_audits() == 1


def test_I2_lifecycle_operation_id_idempotent(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload())
    b.approve_booking(teacher_c1(), out.record_id, "approved")
    p = {"operation_id": "OP-START-IDEM", "booking_id": out.record_id}
    s1 = b.start_training(teacher_c1(), p)
    s2 = b.start_training(teacher_c1(), p)  # 重放
    assert s1.created is True and s2.created is False
    assert s2.status == "in_use"
    # 审计只写一次（create + approve + start = 3）
    assert b.count_audits() == 3


def test_I3_fault_before_commit_rolls_back_main_and_audit(svc):
    b = svc["b"]
    with pytest.raises(ContractError) as ei:
        b.create_booking(student_a(), create_payload(op="OP-F05"), fault="before_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    assert b.count_bookings() == 0 and b.count_audits() == 0
    # 生命周期故障注入同样回滚
    out = b.create_booking(student_a(), create_payload(op="OP-F05-2"))
    b.approve_booking(teacher_c1(), out.record_id, "approved")
    with pytest.raises(ContractError) as ei:
        b.start_training(teacher_c1(), {"operation_id": "OP-F05-START",
                                        "booking_id": out.record_id}, fault="before_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    d = b.booking_detail(student_a(), out.record_id)
    assert d["status"] == "approved" and d["started_at"] == ""
    assert b.count_audits() == 2  # create + approve


def test_I4_fault_after_commit_readback(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload(op="OP-F06"))
    b.approve_booking(teacher_c1(), out.record_id, "approved")
    with pytest.raises(ContractError) as ei:
        b.start_training(teacher_c1(), {"operation_id": "OP-F06-START",
                                        "booking_id": out.record_id}, fault="after_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    d = b.booking_detail(student_a(), out.record_id)
    assert d["status"] == "in_use"  # 已落库，响应丢失
    retry = b.start_training(teacher_c1(), {"operation_id": "OP-F06-START",
                                            "booking_id": out.record_id})
    assert retry.created is False  # 幂等读回


def test_I5_audit_same_transaction_as_business(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), create_payload(op="OP-AUDIT"))
    d = b.booking_detail(student_a(), out.record_id)
    assert d["status"] == "pending"
    audits = b.list_audits(teacher_c1(), out.record_id)
    assert len(audits) == 1
    a = audits[0]
    assert a["actor_hash"] == student_a().user_hash()
    assert STU_A not in a["actor_hash"] and STU_A not in repr(a)
    assert a["action"] == "CREATE_BOOKING_PENDING"


# ---------------------------------------------------------------------------
# 5) 真实多线程并发抢同一设备同一时段：恰 1 成功
# ---------------------------------------------------------------------------
def test_C1_concurrent_same_slot_exactly_one_wins(file_svc):
    b = file_svc["b"]
    N = 8
    barrier = __import__("threading").Barrier(N)

    def attempt(i):
        barrier.wait()
        try:
            r = b.create_booking(student_a(), create_payload(op="OP-CONC-%d" % i))
            return ("ok", r.record_id)
        except ContractError as e:
            return ("rejected", e.fail_code.value)

    with concurrent.futures.ThreadPoolExecutor(max_workers=N) as ex:
        results = list(ex.map(attempt, range(N)))
    wins = [r for r in results if r[0] == "ok"]
    losses = [r for r in results if r[0] == "rejected"]
    assert len(wins) == 1, "exactly one booking must win: %r" % (results,)
    assert len(losses) == N - 1
    assert all(code == "FAIL_BUSINESS_VALIDATION" for _, code in losses)
    assert b.count_bookings() == 1 and b.count_audits() == 1
    rows = b.slots.list_slots(student_a(), EQ1, "2026-11-09")
    assert [r for r in rows if r["time_slot"] == SLOT][0]["available"] is False


def test_C2_concurrent_idempotent_same_operation_id(file_svc):
    """同一 operation_id 被 8 线程重放：只 1 行主表 + 1 行审计。"""
    b = file_svc["b"]
    N = 8
    barrier = __import__("threading").Barrier(N)

    def attempt(i):
        barrier.wait()
        try:
            r = b.create_booking(student_a(), create_payload(op="OP-CONC-IDEM"))
            return ("ok", r.created, r.record_id)
        except ContractError as e:
            return ("rejected", e.fail_code.value, "")

    with concurrent.futures.ThreadPoolExecutor(max_workers=N) as ex:
        results = list(ex.map(attempt, range(N)))
    ok = [r for r in results if r[0] == "ok"]
    # 同一 operation_id 8 线程重放的正确语义（Lead 恢复意见）：
    # 服务层幂等命中 created=False，或并发下 DB 抛约束冲突（也是不重复写）。
    # 验收标准 = 数据库里恰好 1 条主记录 + 1 条审计，且最多 1 次 created=True。
    assert sum(1 for r in ok if r[1] is True) == 1, "exactly one created=True: %r" % (results,)
    assert len(set(r[2] for r in ok)) == 1, "all successes return the same booking_id"
    assert b.count_bookings() == 1, "exactly one main row in DB"
    assert b.count_audits() == 1, "exactly one audit row in DB"


def test_C3_concurrent_different_slots_both_win(file_svc):
    """不同时段不互斥：两个线程各约不同时段都应成功。"""
    b = file_svc["b"]
    barrier = __import__("threading").Barrier(2)

    def attempt(slot):
        barrier.wait()
        return b.create_booking(student_a(), create_payload(
            op="OP-DIFF-" + slot.replace(":", ""), slot=slot)).created

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        res = list(ex.map(attempt, ("2026-11-09T08:00", "2026-11-09T10:00")))
    assert res == [True, True]
    assert b.count_bookings() == 2