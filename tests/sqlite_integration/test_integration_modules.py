"""REAL loopback HTTP integration tests for the four auxiliary modules (主代理集成).

A real ThreadingHTTPServer + httpx drives src/api/extended.py through
V2Application.dispatch. Real SQLite business DB (two bounded contexts), real
Pydantic schemas, real write transactions. NOT a Mock. Still a LOCAL
SUBSTITUTE for PostgreSQL / real model E2E (HALT-4 open).
"""
import json
import os
import sys
import threading
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import pytest
import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api.app import V2Application, make_server
from src.persistence.seed import SYN

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}


@pytest.fixture()
def server(tmp_path):
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def get(c, path, headers=SA):
    return c.get(path, headers=headers)


def post(c, path, body, headers=SA):
    return c.post(path, headers=headers, json=body)


# ---------------- 页面 ----------------
def test_main_page_renders_nine_tabs(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = c.get("/main")
        assert r.status_code == 200
        t = r.text
        for i in range(1, 10):
            assert "sec-" + str(i) in t
        assert "/api/rag/search" in t and "/api/teacher/verify_difficulty" in t


# ---------------- 课程 RAG ----------------
def test_INT_rag_search_resolved_and_answer_no_fabrication(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = get(c, "/api/rag/search?q=" + "轨迹规划" + "&task_version_id=TV-SYN-001").json()
        assert r["ok"] is True and r["local_substitute"] is True
        res = r["result"]
        assert res["resolved"] is True
        # 别班诱饵 / 未授权草稿绝不出现在引用里
        for cit in res["citations"]:
            assert not cit["chunk_id"].startswith("CH-SYN-OTH")
        a = get(c, "/api/rag/answer?q=" + "工件坐标系如何标定" + "&task_version_id=TV-SYN-001").json()
        assert a["ok"] is True and isinstance(a["answer"], str)
        assert "CH-SYN-OTH" not in a["answer"]


def test_INT_rag_verify_detects_fabricated_and_out_of_scope(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = post(c, "/api/rag/verify", {"citation_ids": [
            "CH-SYN-002", "CH-SYN-OTH-001", "NO-SUCH-ID"]}).json()
        v = r["result"]
        assert v["all_resolved"] is False
        assert v["per_id"]["CH-SYN-002"] == "RESOLVED"
        assert v["per_id"]["NO-SUCH-ID"] == "NOT_FOUND_FABRICATED"
        assert v["per_id"]["CH-SYN-OTH-001"] == "OUT_OF_SCOPE"
        assert v["resolved_count"] == 1


def test_INT_rag_cross_version_authz_does_not_leak_user_id(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = get(c, "/api/rag/search?q=x&task_version_id=TV-SYN-OTHER-CLASS")
        assert r.status_code == 403
        j = r.json()
        assert j["fail_code"] == "FAIL_AUTHZ"
        # _safe 必须剥离 detail.user_id 且任何位置不得出现明文 user_id
        blob = json.dumps(j, ensure_ascii=False)
        assert SYN["student_a"] not in blob
        assert "user_id" not in j["detail"]


# ---------------- 任务书 / 教案 / PPT 生成 ----------------
def test_INT_generate_pack_ignores_unauthorized_materials(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = get(c, "/api/generate/pack?task_version_id=TV-SYN-001").json()
        assert j["ok"] is True and "LOCAL SUBSTITUTE" in j["generator"]
        res = j["result"]
        assert res["needs_human_review"] is True
        assert "EV-SYN-001" in res["used_evidence_ids"]
        assert "EV-SYN-DRAFT" in res["ignored_unauthorized_ids"]
        assert "EV-SYN-WRONG" in res["ignored_unauthorized_ids"]
        assert res["task_book_markdown"] and res["lesson_plan_markdown"]
        assert res["ppt_outline"]
        # 生成结果不得出现被忽略资料的 ID
        assert "EV-SYN-DRAFT" not in res["task_book_markdown"]
    # 跨版本生成请求 → 403
    with httpx.Client(base_url=base, timeout=10) as c:
        bad = get(c, "/api/generate/pack?task_version_id=TV-SYN-OTHER-CLASS")
        assert bad.status_code == 403


# ---------------- 教学图片资产 ----------------
def test_INT_assets_only_authorized_and_manifest_has_no_sensitive_fields(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = get(c, "/api/assets").json()
        assert j["ok"] is True
        ids = [a["asset_id"] for a in j["assets"]]
        assert "AST-006" in ids and "AST-001" not in ids
        mf = get(c, "/api/assets/manifest").json()
        row = mf["manifest"][0]
        for forbidden in ("authorization_status", "sensitive_check_status",
                          "source_note", "confidence", "rule_hits"):
            assert forbidden not in row


def test_INT_asset_reuse_teacher_gate_and_compliance_gate(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        # 学生无权复用
        r = post(c, "/api/assets/reuse", {"asset_id": "AST-006", "target": "课次-A"})
        assert r.status_code == 403
        # 教师 + 待确认资产 → 合规硬门禁拒绝
        r = post(c, "/api/assets/reuse", {"asset_id": "AST-001", "target": "课次-A"}, TEACHER)
        assert r.status_code == 403 and r.json()["fail_code"] == "FAIL_AUTHZ"
        # 教师 + 已授权/已复核资产 → 成功
        r = post(c, "/api/assets/reuse", {"asset_id": "AST-006", "target": "课次-A"}, TEACHER)
        assert r.status_code == 200 and r.json()["reuse"]["authorized_at_reuse"] is True
        # 同 (asset_id,target) 幂等：复用记录不增
        r2 = post(c, "/api/assets/reuse", {"asset_id": "AST-006", "target": "课次-A"}, TEACHER)
        assert r2.json()["reuse"]["reuse_id"] == r.json()["reuse"]["reuse_id"]
        assert len(app.extended.catalog.list_reuses()) == 1


# ---------------- 异常上报 ----------------
def test_INT_anomaly_propose_writes_nothing_and_cancel_does_not_write(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        p = post(c, "/api/anomaly/propose", {
            "description": "示教机械臂运行时异响", "category": "EQUIPMENT",
            "severity": 2, "reporter_run_id": "RUN-SYN-A",
            "extracted_features": {"warm": True, "many_shapes": True}}).json()
        assert p["ok"] is True and p["writes"] == 0
        prop = p["proposal"]
        assert prop["status_on_write"] == "student_reported"
        assert app.extended.anomaly.count_reports() == 0
        # CANCEL 不写
        r = post(c, "/api/anomaly/commit", {
            "operation_id": prop["operation_id"], "confirm_action": "CANCEL",
            "proposal": prop}).json()
        assert r["committed"] is False and r["writes"] == 0
        assert app.extended.anomaly.count_reports() == 0


def test_INT_anomaly_confirm_writes_once_and_is_idempotent(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        p = post(c, "/api/anomaly/propose", {
            "description": "示教机械臂运行时异响", "category": "EQUIPMENT",
            "severity": 2, "reporter_run_id": "RUN-SYN-A",
            "extracted_features": {}}).json()["proposal"]
        r1 = post(c, "/api/anomaly/commit", {
            "operation_id": p["operation_id"], "confirm_action": "CONFIRM",
            "proposal": p}).json()
        assert r1["committed"] is True and r1["result"]["status"] == "student_reported"
        assert app.extended.anomaly.count_reports() == 1
        r2 = post(c, "/api/anomaly/commit", {
            "operation_id": p["operation_id"], "confirm_action": "CONFIRM",
            "proposal": p}).json()
        assert r2["result"]["created"] is False
        assert app.extended.anomaly.count_reports() == 1


# ---------------- 预约 / 审批 / 设备 / 报修 ----------------
def test_INT_booking_full_lifecycle_with_permission_gates(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        # 设备列表按本班过滤
        eq = get(c, "/api/booking/equipment").json()["equipment"]
        ids = [e["equipment_id"] for e in eq]
        assert "EQ-SYN-BUS-001" in ids and "EQ-SYN-BUS-003" not in ids
        # 创建预约（学生甲）
        b = post(c, "/api/booking/create", {
            "operation_id": "OP-BK-SYN-001", "equipment_id": "EQ-SYN-BUS-001",
            "time_slot": "2026-11-10 08:00", "purpose": "合成预约"}).json()["result"]
        assert b["status"] == "pending"
        bid = b["record_id"]
        # 重复同一 operation_id → 幂等，不增记录
        b2 = post(c, "/api/booking/create", {
            "operation_id": "OP-BK-SYN-001", "equipment_id": "EQ-SYN-BUS-001",
            "time_slot": "2026-11-10 08:00", "purpose": "合成预约"}).json()["result"]
        assert b2["created"] is False
        assert app.extended.booking.count_bookings() == 1
        # 学生不能审批
        r = post(c, "/api/booking/approve", {"booking_id": bid, "decision": "approved"})
        assert r.status_code in (400, 403)  # 非教师 → FAIL_AUTHZ(403)
        assert r.json()["fail_code"] == "FAIL_AUTHZ"
        # 同一时段重复预约 → 冲突
        r = post(c, "/api/booking/create", {
            "operation_id": "OP-BK-SYN-002", "equipment_id": "EQ-SYN-BUS-001",
            "time_slot": "2026-11-10 08:00", "purpose": "冲突"})
        assert r.json()["fail_code"] == "FAIL_BUSINESS_VALIDATION"
        # 教师审批
        a = post(c, "/api/booking/approve", {"booking_id": bid, "decision": "approved"}, TEACHER).json()["result"]
        assert a["status"] == "approved"
        # 报修 → 教师关闭
        rp = post(c, "/api/booking/repair", {
            "equipment_id": "EQ-SYN-BUS-002", "description": "合成报修"}).json()["result"]
        assert rp["status"] == "open"
        assert app.extended.booking.equipment_status("EQ-SYN-BUS-002") == "in_repair"
        cl = post(c, "/api/booking/close", {"ticket_id": rp["record_id"]}, TEACHER).json()["result"]
        assert cl["status"] == "closed"
        assert app.extended.booking.equipment_status("EQ-SYN-BUS-002") == "available"


def test_INT_student_b_sees_only_own_class_equipment(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        eq = get(c, "/api/booking/equipment", SB).json()["equipment"]
        ids = [e["equipment_id"] for e in eq]
        assert "EQ-SYN-BUS-003" in ids and "EQ-SYN-BUS-001" not in ids


# ---------------- 教师核验 / F09 ----------------
def test_INT_teacher_verification_f09_and_idempotency(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        payload = {"operation_id": "OP-VER-SYN-001", "record_id": "DR-SYN-001",
                   "training_run_id": "RUN-SYN-A", "class_id": "CLASS-SYN-BUS-1",
                   "verdict": "teacher_verified", "comment": "合成核验"}
        # 学生不能核验
        r = post(c, "/api/teacher/verify_difficulty", payload)
        assert r.status_code == 403 and r.json()["fail_code"] == "FAIL_AUTHZ"
        # 教师核验
        v = post(c, "/api/teacher/verify_difficulty", payload, TEACHER).json()["result"]
        assert v["status"] == "teacher_verified" and v["created"] is True
        # F09：claim_status 恒 student_reported，绝不自动升级
        st = get(c, "/api/teacher/difficulty_status?record_id=DR-SYN-001&class_id=CLASS-SYN-BUS-1", TEACHER).json()["status"]
        assert st["claim_status"] == "student_reported"
        assert st["verified"] is True  # 仅由核验行决定
        # 幂等：同一 operation_id 不新增核验行
        v2 = post(c, "/api/teacher/verify_difficulty", payload, TEACHER).json()["result"]
        assert v2["created"] is False
        assert app.extended.verification.count_verifications() == 1


# ---------------- 身份与重启 ----------------
def test_INT_identity_forgery_rejected_at_http_boundary(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = post(c, "/api/rag/verify", {"citation_ids": [], "user_id": "U-SYN-A"})
        assert r.status_code == 400 and r.json()["fail_code"] == "FAIL_SCHEMA"


def test_INT_business_db_reseed_guard_on_restart(server, tmp_path):
    """同一 bus.db 再次构造 ExtendedHandlers 不会因重复 seed 触发 UNIQUE 失败。"""
    from src.api.extended import ExtendedHandlers
    p = str(tmp_path / "again.db")
    e1 = ExtendedHandlers(p)
    e2 = ExtendedHandlers(p)  # 模拟进程重启
    assert e2.booking.count_bookings() == 0
    assert e2.verification.count_verifications() == 0
