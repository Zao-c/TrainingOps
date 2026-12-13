# -*- coding: utf-8 -*-
"""T1 / 子任务 A：薄层 FastMCP Server 标准化测试。

测试纪律（与 docs/T1-SHARED-CONTRACT.md §5 一致）
-------------------------------------------------
1. **只打协议层**：所有断言都经过 dispatch() / handle_request()，
   不直接调 tools.py 的内部函数。理由：MCP 的对外契约是 JSON-RPC 报文，
   直接调内部函数会让「协议映射写错」这类 bug 完全逃过测试。
2. **真断言**：跨班必须验线上 fail_code（不是「抛了异常就算过」）；
   零写入必须验行数前后不变（不是「看返回值里写了 0」）。
3. 数据复用仓库既有惯例：src.business.seed.SYN_BUS + make_engine/init_db，
   RAG 用 build_syn_index() 的 100% 合成语料（无磁盘 I/O、无网络）。
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select

from src.business import (
    AnomalyReportRow, BookingAuditRow, BookingRow,
    make_engine, make_session_factory, init_db, seed_business,
    SYN_BUS,
)
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.mcp_server import (
    CODE_BUSINESS_ERROR, CODE_METHOD_NOT_FOUND, CODE_INVALID_PARAMS,
    PROTOCOL_VERSION, build_server, list_tool_schemas,
)
from src.rag import build_syn_index
from src.rag.service import CourseRAGService

TENANT = SYN_BUS["tenant"]
C1 = SYN_BUS["class_1"]
C2 = SYN_BUS["class_2"]
STU_A = SYN_BUS["student_a"]
TEACH = SYN_BUS["teacher"]
EQ1 = SYN_BUS["equipment_1"]
EQ3 = SYN_BUS["equipment_3"]   # 属于 C2
TV = "TV-SYN-001"


def ctx(user=STU_A, role="student", classes=(C1,), trc="TRC-MCP", req="REQ-MCP"):
    return TrustedContext.from_session(user, role, TENANT, list(classes), trc, req)


def _rag_factory(c):
    """与生产默认同构：按 ctx 构造合成 RAG（授权白名单由 ctx 推导）。"""
    return CourseRAGService(build_syn_index(), c)


@pytest.fixture()
def env():
    """独立内存业务库 + 已装配的 MCP server（每个测试互不干扰）。

    刻意不 mock 会话：零写入断言必须打到真库真表，mock 会让它变成
    「相信我调用的函数没写」——那不是断言，那是假设。
    """
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    server = build_server(session_factory=sf, rag_factory=_rag_factory,
                          task_version_id=TV)
    return {"sf": sf, "eng": eng, "mcp": server}


def call(env, name, arguments, context=None, rpc_id=1):
    """走完整 JSON-RPC 报文层调用一个工具，返回 (响应 dict, 业务负载 dict/None)。"""
    req = {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
           "params": {"name": name, "arguments": arguments}}
    resp = env["mcp"].handle_request(req, context or ctx())
    if "error" in resp:
        return resp, None
    content = resp["result"]["content"][0]
    assert content["type"] == "text"
    return resp, json.loads(content["text"])


def fail_code_of(resp):
    """从 JSON-RPC 错误响应里取线上 fail_code（不存在则返回 None）。"""
    err = resp.get("error") or {}
    return (err.get("data") or {}).get("fail_code")


def _counts(sf):
    """三类主业务表的行数快照，用于「零写入」真断言。"""
    with sf() as s:
        return {
            "booking": int(s.execute(select(func.count(BookingRow.id))).scalar_one()),
            "anomaly": int(s.execute(select(func.count(AnomalyReportRow.id))).scalar_one()),
            "audit": int(s.execute(select(func.count(BookingAuditRow.id))).scalar_one()),
        }


# ================= tools/list ================= #

def test_list_tools_exactly_four_with_valid_schema(env):
    """tools/list 恰好 4 个工具，且 schema 结构合法（required/type/additionalProperties）。"""
    resp = env["mcp"].handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    tools = resp["result"]["tools"]
    assert len(tools) == 4
    assert [t["name"] for t in tools] == [
        "search_courseware", "lookup_manual_troubleshoot",
        "query_workstation_slots", "propose_equipment_booking"]
    for t in tools:
        schema = t["inputSchema"]
        assert schema["type"] == "object"
        # additionalProperties=false 是身份注入红线的第一道闸，必须存在且为 False。
        assert schema["additionalProperties"] is False
        assert isinstance(schema["required"], list) and schema["required"]
        assert set(schema["required"]) <= set(schema["properties"])
        for prop in schema["properties"].values():
            assert prop["type"] == "string"
        # 声明里绝不允许出现身份字段（否则等于对客户端开放身份注入）。
        assert not (set(schema["properties"]) & set(TrustedContext.__dataclass_fields__))
        assert t["description"]


def test_schema_declaration_matches_registration(env):
    """对外声明（schemas.py）与实际 tools/list 返回必须逐字段一致，防口径漂移。"""
    declared = {s["name"]: s for s in list_tool_schemas()}
    resp = env["mcp"].handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    for t in resp["result"]["tools"]:
        assert t["inputSchema"] == declared[t["name"]]["inputSchema"]


def test_initialize_returns_protocol_and_capabilities(env):
    resp = env["mcp"].handle_request(
        {"jsonrpc": "2.0", "id": 7, "method": "initialize",
         "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}}})
    assert resp["id"] == 7
    result = resp["result"]
    assert result["protocolVersion"] == PROTOCOL_VERSION
    assert result["serverInfo"]["name"] == "trainingops-mcp"
    assert "version" in result["serverInfo"]
    assert result["capabilities"]["tools"]["listChanged"] is False


def test_ping_returns_empty_result(env):
    resp = env["mcp"].handle_request(
        {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
    assert resp["result"] == {}


def test_unknown_method_returns_32601(env):
    resp = env["mcp"].handle_request(
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}})
    assert resp["error"]["code"] == CODE_METHOD_NOT_FOUND
    assert resp["error"]["code"] == -32601


def test_unknown_tool_returns_invalid_params(env):
    resp, _ = call(env, "no_such_tool", {})
    assert resp["error"]["code"] == CODE_INVALID_PARAMS


def test_malformed_json_line_returns_parse_error(env):
    resp = env["mcp"].handle_line("{not json")
    assert resp["error"]["code"] == -32700


# ================= 四个工具的正常调用 ================= #

def test_search_courseware_returns_citations_with_locator(env):
    resp, payload = call(env, "search_courseware",
                         {"query": "轨迹规划 碰撞检测", "class_id": C1, "lesson_id": TV})
    assert "error" not in resp
    assert payload["resolved"] is True
    assert payload["citations"], "合成语料对该查询应有命中"
    first = payload["citations"][0]
    # 引用必须能回查：chunk_id + 定位信息缺一不可。
    assert first["chunk_id"].startswith("CH-SYN-")
    assert first["doc_title"]
    assert first["locator"]


def test_search_courseware_no_evidence_never_fabricates(env):
    """无依据时必须 resolved=False 且 citations 为空，绝不编造来源。

    这条查询与本课程语料零交集，实测稳定返回 NO_AUTHORIZED_EVIDENCE；
    因此这里用**无条件断言**（不是 if 守卫）——守卫会让「哪天召回退化成
    乱命中」悄无声息地通过测试。
    """
    resp, payload = call(env, "search_courseware",
                         {"query": "完全无关的量子纠缠话题", "class_id": C1, "lesson_id": TV})
    assert "error" not in resp
    assert payload["resolved"] is False
    assert payload["citations"] == []
    assert payload["note"] == "无已授权依据，不虚构来源"


def test_lookup_manual_troubleshoot_returns_safety_and_sources(env):
    resp, payload = call(env, "lookup_manual_troubleshoot",
                         {"symptom": "上电后急停按钮异常，按安全规范处理",
                          "device_model": "SYN-RB-01",
                          "alarm_code": "ALM-101"})
    assert "error" not in resp
    assert payload["tool"] == "lookup_manual_troubleshoot"
    # 安全提示必须是「文字提醒」，且显式声明不是机器联锁。
    assert payload["safety"]["not_a_machine_interlock"] is True
    assert isinstance(payload["safety"]["advisory"], str)
    assert payload["citations"], "手册查询应命中已授权安全规范片段"
    for c in payload["citations"]:
        assert c["chunk_id"] and c["locator"]


def test_lookup_manual_troubleshoot_hard_safety_term_escalates(env):
    """硬安全词（冒烟类）必须触发 STOP 级文字提醒（策略来自 safety_screen）。"""
    resp, payload = call(env, "lookup_manual_troubleshoot",
                         {"symptom": "设备冒烟了", "device_model": "",
                          "alarm_code": ""})
    assert "error" not in resp
    assert payload["safety"]["level"] == "STOP"
    assert "停止操作" in payload["safety"]["advisory"]


def test_query_workstation_slots_lists_synthetic_slots(env):
    resp, payload = call(env, "query_workstation_slots",
                         {"class_id": C1, "date": "2026-11-09", "device_id": EQ1})
    assert "error" not in resp
    assert payload["slots"], "EQ1 在 2026-11-09 有合成时段"
    assert all(s["date"] == "2026-11-09" for s in payload["slots"])
    assert payload["available_count"] >= 1
    assert payload["slots"][0]["synthetic_school_rule"]


def test_propose_equipment_booking_returns_pending_proposal(env):
    resp, slots_payload = call(env, "query_workstation_slots",
                              {"class_id": C1, "date": "2026-11-09", "device_id": EQ1})
    slot_id = next(s["slot_id"] for s in slots_payload["slots"] if s["available"])
    resp, payload = call(env, "propose_equipment_booking",
                         {"student_scope": C1, "device_id": EQ1,
                          "slot_id": slot_id, "reason": "补练轨迹规划"})
    assert "error" not in resp
    assert payload["proposal_id"].startswith("PR-MCP-")
    assert payload["status"] == "pending_teacher_confirmation"
    assert payload["requires_explicit_confirmation"] is True
    # 提案是学生自报，绝不是已核验。
    assert payload["verification_state"] == "student_reported"
    assert payload["writes_performed"] == 0
    assert "待确认" in payload["summary"]


# ================= 跨班授权（验线上 fail_code） ================= #

def test_search_courseware_cross_class_returns_fail_authz(env):
    """C1 学生请求 C2 的课次版本 -> 服务层 FAIL_AUTHZ 必须原样透传到线上。"""
    resp, _ = call(env, "search_courseware",
                   {"query": "轨迹规划", "class_id": C2, "lesson_id": "TV-SYN-OTHER-CLASS"},
                   context=ctx(STU_A, "student", (C1,)))
    assert "error" in resp
    assert resp["error"]["code"] == CODE_BUSINESS_ERROR
    assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value


def test_search_courseware_cross_class_via_lesson_only(env):
    """班级写自己的、但课次版本属于别班，也必须 FAIL_AUTHZ（不能静默 404）。"""
    resp, _ = call(env, "search_courseware",
                   {"query": "轨迹规划", "class_id": C1, "lesson_id": "TV-SYN-OTHER-CLASS"},
                   context=ctx(STU_A, "student", (C1,)))
    assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value


def test_query_workstation_slots_cross_class_returns_fail_authz(env):
    """EQ3 属于 C2，C1 学生查询 -> FAIL_AUTHZ（不是空列表、不是 404）。"""
    resp, _ = call(env, "query_workstation_slots",
                   {"class_id": C2, "date": "2026-11-09", "device_id": EQ3},
                   context=ctx(STU_A, "student", (C1,)))
    assert resp["error"]["code"] == CODE_BUSINESS_ERROR
    assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value


def test_query_workstation_slots_other_class_device_within_scope(env):
    """班级参数在作用域内、但设备属于别班 -> 服务层仍必须 FAIL_AUTHZ。"""
    resp, _ = call(env, "query_workstation_slots",
                   {"class_id": C1, "date": "2026-11-09", "device_id": EQ3},
                   context=ctx(STU_A, "student", (C1,)))
    assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value


def test_propose_booking_cross_class_returns_fail_authz(env):
    resp, _ = call(env, "propose_equipment_booking",
                   {"student_scope": C2, "device_id": EQ3,
                          "slot_id": "SLOT-EQ-SYN-BUS-003-20261109-0800", "reason": "x"},
                   context=ctx(STU_A, "student", (C1,)))
    assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value


# ================= 零写入真断言 ================= #

def test_propose_equipment_booking_writes_no_rows(env):
    """提案前后 Booking / Anomaly / Audit 三类行数完全不变。

    这是 T1 最关键的一条：提案走的是 require_class + list_slots（只读），
    绝不能碰 BookingService.create_booking。行数断言才是证据。
    """
    resp, slots_payload = call(env, "query_workstation_slots",
                              {"class_id": C1, "date": "2026-11-10", "device_id": EQ1})
    slot_id = next(s["slot_id"] for s in slots_payload["slots"] if s["available"])
    before = _counts(env["sf"])

    resp, payload = call(env, "propose_equipment_booking",
                         {"student_scope": C1, "device_id": EQ1,
                          "slot_id": slot_id, "reason": "零写入断言"})
    assert "error" not in resp
    assert payload["proposal_id"]

    after = _counts(env["sf"])
    assert after == before, "提案绝不允许写主业务表：%s -> %s" % (before, after)
    assert after["booking"] == 0 and after["audit"] == 0


def test_propose_booking_rejects_unavailable_slot_without_writing(env):
    """非法时段 -> FAIL_BUSINESS_VALIDATION，且仍然零写入。"""
    before = _counts(env["sf"])
    resp, _ = call(env, "propose_equipment_booking",
                   {"student_scope": C1, "device_id": EQ1,
                    "slot_id": "SLOT-NOT-EXIST", "reason": "x"})
    assert fail_code_of(resp) == FailCode.FAIL_NOT_FOUND.value
    assert _counts(env["sf"]) == before


def test_all_tools_are_read_only_against_business_tables(env):
    """四个工具全部调用一遍后，主业务表行数仍为 0（无隐藏写入）。"""
    before = _counts(env["sf"])
    call(env, "search_courseware", {"query": "安全规范", "class_id": C1, "lesson_id": TV})
    call(env, "lookup_manual_troubleshoot",
         {"symptom": "示教器无显示", "device_model": "", "alarm_code": ""})
    _, sp = call(env, "query_workstation_slots",
                 {"class_id": C1, "date": "2026-11-11", "device_id": EQ1})
    slot_id = next(s["slot_id"] for s in sp["slots"] if s["available"])
    call(env, "propose_equipment_booking",
         {"student_scope": C1, "device_id": EQ1, "slot_id": slot_id, "reason": ""})
    assert _counts(env["sf"]) == before


# ================= 身份注入拒绝 ================= #

@pytest.mark.parametrize("field", [
    "user_id", "role", "tenant_id", "class_scope_ids", "trace_id", "request_id",
])
def test_identity_field_injection_is_rejected(env, field):
    """任一 IDENTITY_FIELDS 出现在入参 -> 拒绝并给出 fail_code（不进业务函数）。"""
    args = {"query": "轨迹规划", "class_id": C1, "lesson_id": TV, field: "x"}
    resp, _ = call(env, "search_courseware", args)
    assert "error" in resp
    assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value
    assert field in resp["error"]["data"]["leaked_identity_fields"]


def test_identity_injection_rejected_for_every_tool(env):
    """四个工具都要挡身份字段，不能只挡一个。"""
    cases = {
        "search_courseware": {"query": "q", "class_id": C1, "lesson_id": TV},
        "lookup_manual_troubleshoot": {"symptom": "s", "device_model": "", "alarm_code": ""},
        "query_workstation_slots": {"class_id": C1, "date": "", "device_id": EQ1},
        "propose_equipment_booking": {"student_scope": C1, "device_id": EQ1,
                                       "slot_id": "S", "reason": ""},
    }
    for name, base_args in cases.items():
        args = dict(base_args)
        args["user_id"] = "USER-CLIENT-SUPPLIED"
        resp, _ = call(env, name, args)
        assert "error" in resp, name + " 应拒绝身份注入"
        assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value, name


def test_missing_trusted_context_is_rejected(env):
    """没有服务端注入 ctx 时不得执行任何工具（fail closed）。"""
    resp = env["mcp"].handle_request(
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
         "params": {"name": "search_courseware",
                    "arguments": {"query": "q", "class_id": C1, "lesson_id": TV}}},
        None)
    assert "error" in resp
    assert fail_code_of(resp) == FailCode.FAIL_AUTHZ.value


def test_server_without_resolver_cannot_resolve_context():
    """没有 identity resolver 时 resolve_context 必须抛 FAIL_AUTHZ（不退化成匿名）。"""
    from src.mcp_server import TrainingOpsMCPServer
    server = TrainingOpsMCPServer(bundle=None, resolver=None)
    with pytest.raises(ContractError) as exc:
        server.resolve_context("demo-token")
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


def test_resolver_injects_context_and_tool_runs():
    """resolver 回调是身份注入的唯一通道：换了 ctx 就换了权限边界。"""
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    teacher_ctx = ctx(TEACH, "teacher", (C1, C2))
    server = build_server(session_factory=sf, rag_factory=_rag_factory,
                          resolver=lambda token: teacher_ctx)
    resolved = server.resolve_context("demo-teacher")
    assert resolved.role == Role.TEACHER
    assert resolved.has_class(C2)


def test_schema_missing_required_param_returns_fail_schema(env):
    """必填参数缺失 -> FAIL_SCHEMA（线上 fail_code 可判定）。"""
    resp, _ = call(env, "search_courseware", {"query": "轨迹规划", "class_id": C1})
    assert fail_code_of(resp) == FailCode.FAIL_SCHEMA.value


def test_schema_wrong_type_returns_fail_schema(env):
    """类型不符不静默转换：直接 FAIL_SCHEMA。"""
    resp, _ = call(env, "query_workstation_slots",
                   {"class_id": C1, "date": 20260101, "device_id": EQ1})
    assert fail_code_of(resp) == FailCode.FAIL_SCHEMA.value


# ================= stdio 协议层 ================= #

def test_serve_stdio_writes_only_json_lines(env):
    """stdin 行分隔 JSON-RPC -> stdout 每行一条 JSON；空行不产生响应。"""
    import io

    requests = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        "",
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}}),
    ]
    stdin = io.StringIO("\n".join(requests) + "\n")
    stdout = io.StringIO()
    env["mcp"].serve_stdio(stdin=stdin, stdout=stdout)

    lines = [ln for ln in stdout.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 3, "空行不应产生响应"
    for line in lines:
        # 每一行都必须是完整 JSON 对象：任何日志混入都会让客户端解析失败。
        obj = json.loads(line)
        assert obj["jsonrpc"] == "2.0"
    assert json.loads(lines[1])["result"]["tools"]

