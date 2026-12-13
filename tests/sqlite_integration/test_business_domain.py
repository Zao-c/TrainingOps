"""业务域服务（模块 5）真实断言测试 / Real assertions against executed code.

LOCAL SUBSTITUTE evidence only: SQLite (StaticPool :memory: / tmp_path file),
rule-based "multimodal" classifier, synthetic identities via TrustedContext.from_session.
NOT real PostgreSQL, NOT a real vision model, NOT production E2E.
Every test asserts against real executed code; no mocks masquerading as integration.
"""
import pytest
from sqlalchemy import select, func

from src.contracts import (
    Role, TrustedContext, ContractError, FailCode, DifficultyStatus,
)
from src.business import (
    Base, make_engine, make_session_factory, init_db,
    seed_business, SYN_BUS,
    VerificationService, AnomalyService, BookingService,
    classify_from_features, classify_triple,
    VerificationRecordRow, AuditVerificationRow,
    AnomalyReportRow, AnomalyAuditRow,
    EquipmentRow, BookingRow, RepairTicketRow, BookingAuditRow,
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


# ---------------------------------------------------------------------------
# fixtures & identity factories (server-side TrustedContext, never from input)
# ---------------------------------------------------------------------------
@pytest.fixture()
def svc():
    """每个测试独占一个 SQLite 内存库（StaticPool 共享连接），避免状态串扰。"""
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    return {
        "v": VerificationService(sf),
        "a": AnomalyService(sf),
        "b": BookingService(sf),
        "sf": sf,
        "eng": eng,
    }


def student_a():
    return TrustedContext.from_session(STU_A, Role.STUDENT, TENANT, [C1],
                                       "TRC-A", "REQ-A")


def student_b():
    return TrustedContext.from_session(STU_B, Role.STUDENT, TENANT, [C2],
                                       "TRC-B", "REQ-B")


def student_a_wrong_scope():
    return TrustedContext.from_session(STU_A, Role.STUDENT, TENANT, [C2],
                                       "TRC-A2", "REQ-A2")


def teacher_c1():
    return TrustedContext.from_session(TEACH, Role.TEACHER, TENANT, [C1],
                                       "TRC-T1", "REQ-T1")


def teacher_wrong_scope():
    return TrustedContext.from_session(TEACH, Role.TEACHER, TENANT, [C2],
                                       "TRC-T2", "REQ-T2")


def verify_payload(op="OP-VER-1", record_id="DR-SYN-STUDENT-CLAIM", verdict="teacher_verified"):
    return {"operation_id": op, "record_id": record_id,
            "training_run_id": "TR-SYN-BUS-RUN", "class_id": C1,
            "verdict": verdict, "comment": "核验通过：合成证据一致"}


def anomaly_payload():
    return {"reporter_run_id": "TR-SYN-BUS-RUN", "category": "SAFETY",
            "severity": 2, "description": "  合成描述：  工位出现红色警示标识  ",
            "image_ref": "SYN-IMG-REF-001",
            "extracted_features": {"color": "red", "shape": "circle", "edge_density": 0.8}}


def count(sf, model):
    with sf() as s:
        return int(s.execute(select(func.count(model.id))).scalar_one())


# ===========================================================================
# (A) 教师反馈与核验 / verification
# ===========================================================================
def test_A1_student_claim_alone_is_never_verification(svc):
    """学生自述记录（纯字符串 id，无 Agent import）本身绝非核验；verified 仅在
    verify_difficulty 之后出现。claim_status 恒为 student_reported。"""
    v = svc["v"]
    before = v.difficulty_status_for_teacher(teacher_c1(), C1, "DR-SYN-STUDENT-CLAIM")
    assert before["claim_status"] == DifficultyStatus.STUDENT_REPORTED.value
    assert before["verified"] is False and before["verdict"] is None
    assert before["verification_id"] is None
    assert v.count_verifications() == 0

    out = v.verify_difficulty(teacher_c1(), verify_payload())
    assert out.created is True and out.status == "teacher_verified"

    after = v.difficulty_status_for_teacher(teacher_c1(), C1, "DR-SYN-STUDENT-CLAIM")
    assert after["verified"] is True and after["verdict"] == "teacher_verified"
    assert after["verification_id"] == out.record_id
    assert after["claim_status"] == "student_reported"  # 声明状态绝不自动翻转
    assert v.count_verifications() == 1


def test_A2_student_cannot_verify_and_cross_class_denied(svc):
    v = svc["v"]
    with pytest.raises(ContractError) as ei:
        v.verify_difficulty(student_a(), verify_payload(op="OP-VER-STU"))
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as ei:
        v.verify_difficulty(teacher_wrong_scope(), verify_payload(op="OP-VER-X"))
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert v.count_verifications() == 0 and v.count_audit_verifications() == 0


def test_A3_idempotent_operation_id_no_second_row_or_audit(svc):
    v = svc["v"]
    r1 = v.verify_difficulty(teacher_c1(), verify_payload(op="OP-IDEM-A"))
    r2 = v.verify_difficulty(teacher_c1(), verify_payload(op="OP-IDEM-A"))
    assert r1.created is True and r2.created is False
    assert r2.record_id == r1.record_id
    assert v.count_verifications() == 1 and v.count_audit_verifications() == 1


def test_A4_fault_before_commit_rolls_back_both_rows(svc):
    v = svc["v"]
    with pytest.raises(ContractError) as ei:
        v.verify_difficulty(teacher_c1(), verify_payload(op="OP-F05-A"), fault="before_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    assert v.count_verifications() == 0 and v.count_audit_verifications() == 0


def test_A5_fault_after_commit_readback_and_retry(svc):
    v = svc["v"]
    with pytest.raises(ContractError) as ei:
        v.verify_difficulty(teacher_c1(), verify_payload(op="OP-F06-A"), fault="after_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    found = v.find_by_operation_id("OP-F06-A")
    assert found is not None and found["status"] == "teacher_verified"
    assert found["record_id"].startswith("VR-")
    assert v.count_verifications() == 1 and v.count_audit_verifications() == 1
    retry = v.verify_difficulty(teacher_c1(), verify_payload(op="OP-F06-A"))
    assert retry.created is False and retry.record_id == found["record_id"]
    assert v.count_verifications() == 1 and v.count_audit_verifications() == 1


def test_A6_teacher_list_scope_hardened(svc):
    v = svc["v"]
    v.verify_difficulty(teacher_c1(), verify_payload(op="OP-LIST-A"))
    rows = v.list_verifications_for_teacher(teacher_c1(), C1)
    assert len(rows) == 1 and rows[0]["verdict"] == "teacher_verified"
    with pytest.raises(ContractError) as ei:
        v.list_verifications_for_teacher(teacher_c1(), C2)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_A7_identity_fields_in_payload_rejected(svc):
    v = svc["v"]
    bad = verify_payload(op="OP-LEAK-A")
    bad["user_id"] = "ATTACKER-SYN"  # 身份字段绝不能由调用方提供
    with pytest.raises(ContractError) as ei:
        v.verify_difficulty(teacher_c1(), bad)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    assert v.count_verifications() == 0


# ===========================================================================
# (B) 异常报告 / anomaly
# ===========================================================================
def test_B1_classify_from_features_is_deterministic_and_explainable():
    f = {"color": "red", "shape": "circle", "edge_density": 0.8}
    r1 = classify_from_features(f)
    r2 = classify_from_features(dict(f))
    assert r1 == r2  # 确定性
    assert r1["category"] == "SAFETY" and r1["confidence"] == 0.90
    assert "规则1" in r1["reason"] and "edge_density" in r1["reason"]
    cat, conf, reason = classify_triple(f)
    assert (cat, conf, reason) == (r1["category"], r1["confidence"], r1["reason"])
    assert classify_from_features(None)["category"] == "OTHER"
    assert classify_from_features({"sequence_out_of_order": True})["category"] == "PROCESS"
    assert classify_from_features({"texture": "abrasive"})["category"] == "MATERIAL"


def test_B2_proposal_writes_nothing_and_is_human_confirmable(svc):
    a = svc["a"]
    prop = a.build_anomaly_proposal(student_a(), anomaly_payload())
    assert prop["operation_id"].startswith("OP-")
    assert prop["normalized_description"] == "合成描述： 工位出现红色警示标识"
    assert prop["suggested_category"] == "SAFETY" and prop["suggested_confidence"] == 0.90
    assert prop["confirm_choices"] == ["CONFIRM", "MODIFY", "CANCEL"]
    assert "建议类别=SAFETY" in prop["preview_text"]
    assert prop["status_on_write"] == "student_reported"
    assert a.count_reports() == 0 and a.count_audits() == 0  # 写 NOTHING


def test_B3_cancel_and_modify_write_nothing(svc):
    a = svc["a"]
    prop = a.build_anomaly_proposal(student_a(), anomaly_payload())
    assert a.commit_anomaly(student_a(), prop, "CANCEL") is None
    assert a.commit_anomaly(student_a(), prop, "MODIFY") is None
    assert a.count_reports() == 0 and a.count_audits() == 0


def test_B4_confirm_writes_exactly_one_report_plus_audit(svc):
    a = svc["a"]
    prop = a.build_anomaly_proposal(student_a(), anomaly_payload())
    out = a.commit_anomaly(student_a(), prop, "CONFIRM")
    assert out.created is True and out.status == "student_reported"
    assert a.count_reports() == 1 and a.count_audits() == 1
    with svc["sf"]() as s:
        row = s.execute(select(AnomalyReportRow)).scalars().one()
        assert row.status == "student_reported"  # F09: 绝不自动升级
        assert row.category == "SAFETY"
        assert row.extracted_features_json.find("red") >= 0  # ensure_ascii=False 中文友好


def test_B5_duplicate_operation_id_idempotent(svc):
    a = svc["a"]
    prop = a.build_anomaly_proposal(student_a(), anomaly_payload())
    r1 = a.commit_anomaly(student_a(), prop, "CONFIRM")
    r2 = a.commit_anomaly(student_a(), prop, "CONFIRM")
    assert r1.created is True and r2.created is False
    assert r1.record_id == r2.record_id
    assert a.count_reports() == 1 and a.count_audits() == 1


def test_B6_before_commit_rollback_and_after_commit_readback(svc):
    a = svc["a"]
    p1 = a.build_anomaly_proposal(student_a(), anomaly_payload())
    with pytest.raises(ContractError) as ei:
        a.commit_anomaly(student_a(), p1, "CONFIRM", fault="before_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    assert a.count_reports() == 0 and a.count_audits() == 0

    p2 = a.build_anomaly_proposal(student_a(), anomaly_payload())
    with pytest.raises(ContractError):
        a.commit_anomaly(student_a(), p2, "CONFIRM", fault="after_commit")
    found = a.find_by_operation_id(p2["operation_id"])
    assert found is not None and found["status"] == "student_reported"
    assert a.count_reports() == 1 and a.count_audits() == 1


def test_B7_non_teacher_cannot_verify_anomaly(svc):
    a = svc["a"]
    prop = a.build_anomaly_proposal(student_a(), anomaly_payload())
    out = a.commit_anomaly(student_a(), prop, "CONFIRM")
    payload = {"operation_id": "OP-ANOM-VER-1", "report_id": out.record_id,
               "class_id": C1, "verdict": "teacher_verified"}
    with pytest.raises(ContractError) as ei:
        a.verify_anomaly(student_a(), payload)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as ei:
        a.verify_anomaly(teacher_wrong_scope(), payload)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert a.count_verifications() == 0
    ok = a.verify_anomaly(teacher_c1(), payload)
    assert ok.created is True and ok.status == "teacher_verified"
    assert a.count_verifications() == 1
    # 核验绝不改写报告自身 status
    with svc["sf"]() as s:
        assert s.execute(select(AnomalyReportRow)).scalars().one().status == "student_reported"


# ===========================================================================
# (C) 预约 / 审批 / 设备 / 报修
# ===========================================================================
def test_C1_conflict_blocked_no_double_booking(svc):
    b = svc["b"]
    slot = "2026-11-09T08:00"
    out = b.create_booking(student_a(), {"operation_id": "OP-BK-1", "equipment_id": EQ1,
                                         "time_slot": slot, "purpose": "合成用途-练习"})
    assert out.created is True and out.status == "pending"
    with pytest.raises(ContractError) as ei:
        b.create_booking(student_a(), {"operation_id": "OP-BK-2", "equipment_id": EQ1,
                                       "time_slot": slot, "purpose": "重复占用"})
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert b.count_bookings() == 1  # 冲突未产生第二行
    # 不同时段仍可预约
    out2 = b.create_booking(student_a(), {"operation_id": "OP-BK-3", "equipment_id": EQ1,
                                          "time_slot": "2026-11-09T09:00", "purpose": "另一时段"})
    assert out2.created is True
    assert b.count_bookings() == 2


def test_C2_teacher_only_approval_and_cross_class_denied(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), {"operation_id": "OP-BK-AP", "equipment_id": EQ2,
                                         "time_slot": "2026-11-09T10:00", "purpose": "x"})
    with pytest.raises(ContractError) as ei:
        b.approve_booking(student_a(), out.record_id, "approved")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ  # 学生不能审批
    with pytest.raises(ContractError) as ei:
        b.approve_booking(teacher_wrong_scope(), out.record_id, "approved")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ  # 跨班拒绝
    ok = b.approve_booking(teacher_c1(), out.record_id, "approved")
    assert ok.status == "approved"
    assert len(b.list_bookings(teacher_c1(), C1)) == 1
    with pytest.raises(ContractError) as ei:
        b.list_bookings(teacher_c1(), C2)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_C3_illegal_transition_rejected(svc):
    b = svc["b"]
    out = b.create_booking(student_a(), {"operation_id": "OP-BK-TR", "equipment_id": EQ2,
                                         "time_slot": "2026-11-09T11:00", "purpose": "x"})
    b.approve_booking(teacher_c1(), out.record_id, "approved")
    with pytest.raises(ContractError) as ei:
        b.approve_booking(teacher_c1(), out.record_id, "approved")  # 重复审批
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    with pytest.raises(ContractError) as ei:
        b.approve_booking(teacher_c1(), out.record_id, "rejected")  # approved 不能再 reject
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert b.count_bookings() == 1
    assert b.count_audits() == 2  # create 1 + approve 1，非法迁移不产生审计


def test_C4_repair_open_and_equipment_in_repair_atomic(svc):
    b = svc["b"]
    assert b.equipment_status(EQ1) == "available"
    out = b.report_repair(student_a(), {"equipment_id": EQ1, "description": "合成：异响"})
    assert out.created is True and out.status == "open"
    assert b.equipment_status(EQ1) == "in_repair"
    assert b.count_tickets() == 1 and b.count_audits() == 1
    with pytest.raises(ContractError) as ei:
        b.create_booking(student_a(), {"operation_id": "OP-BK-BLOCKED", "equipment_id": EQ1,
                                       "time_slot": "2026-11-09T12:00", "purpose": "报修后预约"})
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_C5_repair_rollback_on_fault(svc):
    b = svc["b"]
    with pytest.raises(ContractError) as ei:
        b.report_repair(student_a(), {"equipment_id": EQ1, "description": "故障注入"},
                        fault="before_commit")
    assert ei.value.fail_code is FailCode.FAIL_DB
    assert b.equipment_status(EQ1) == "available"  # 设备状态与工单一并回滚
    assert b.count_tickets() == 0 and b.count_audits() == 0


def test_C6_close_repair_restores_available_and_guards_transition(svc):
    b = svc["b"]
    out = b.report_repair(student_a(), {"equipment_id": EQ1, "description": "合成：需检修"})
    with pytest.raises(ContractError) as ei:
        b.close_repair(student_a(), out.record_id)  # 教师-only
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    closed = b.close_repair(teacher_c1(), out.record_id)
    assert closed.status == "closed"
    assert b.equipment_status(EQ1) == "available"
    with pytest.raises(ContractError) as ei:
        b.close_repair(teacher_c1(), out.record_id)  # 重复关闭
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert b.count_tickets() == 1


def test_C7_audit_never_leaks_plaintext_user_id(svc):
    """审计/追踪中出现的是 actor_hash（sha256 前 12 位），不是明文 user_id。"""
    b = svc["b"]
    out = b.create_booking(student_a(), {"operation_id": "OP-BK-HASH", "equipment_id": EQ2,
                                         "time_slot": "2026-11-09T13:00", "purpose": "x"})
    assert "user_id" not in out.masked_trace
    assert out.masked_trace["user_hash"] == student_a().user_hash()
    assert STU_A not in repr(out.masked_trace)
    with svc["sf"]() as s:
        audit = s.execute(select(BookingAuditRow).where(
            BookingAuditRow.operation_id == "OP-BK-HASH")).scalars().one()
        assert audit.actor_hash == student_a().user_hash()
        assert STU_A not in audit.actor_hash


def test_BUS_FILE_DB_engine_single_transaction_file_backed(tmp_path):
    """文件型 SQLite（非 :memory:）同样可用：额外验证 seed + 单事务写。"""
    url = "sqlite:///" + str(tmp_path / "bus_syn.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    a = AnomalyService(sf)
    prop = a.build_anomaly_proposal(student_a(), anomaly_payload())
    out = a.commit_anomaly(student_a(), prop, "CONFIRM")
    assert out.created is True
    assert a.count_reports() == 1 and a.count_audits() == 1
    with sf() as s:
        eq = s.execute(select(EquipmentRow)).scalars().all()
        assert len(eq) == 3  # seed: 3 设备, 0 预约, 0 工单
        assert s.execute(select(func.count(BookingRow.id))).scalar_one() == 0
        assert s.execute(select(func.count(RepairTicketRow.id))).scalar_one() == 0
