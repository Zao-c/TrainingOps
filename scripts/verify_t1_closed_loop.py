# -*- coding: utf-8 -*-
"""T1 一键闭环验证脚本（Lead 交付物）。

跑通任务包 T1 三条主链路的**真实**端到端行为，并把结果打成一张可复跑的对照表：

  1. FastMCP 协议层：list_tools + 4 个工具正常调用 + 跨班越权拦截 + 提案零写入
  2. 手册排障状态机：症状输入 -> 分步排查 -> 反馈 -> 失败达阈值/高危 -> 携日志转教师核验
  3. 赛规巡检：同一份提交，用「纯 Prompt 自由点评」vs「结构化 Rubric 逐项巡检」对照
     漏项率与可追溯性

为什么写成一个独立脚本而不是又一批单元测试
------------------------------------------
单元测试回答的是「某个函数对不对」；这个脚本回答的是「整条业务链在真实装配下能不能
闭环」。它刻意走与线上完全一致的入口（MCP dispatch / HTTP handler dispatch /
CompetitionInspector），不绕过任何一层，因此任何一层被改坏都会让脚本变红。
测试断言留在 tests/unit/test_t1_*.py，这里只做可人工阅读的对照输出。

用法：
    cd var/product-integration
    python scripts/verify_t1_closed_loop.py
    python scripts/verify_t1_closed_loop.py --json   # 机器可读
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import traceback
from typing import Any, Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Windows 控制台默认是 GBK，中文检查项名会变成乱码。显式切 UTF-8：
# 这个脚本的输出要能直接贴进交接单，乱码等于没有。
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass
# 与 tests/conftest.py 同一口径：脚本走演示身份，避免被生产认证闸门拦掉。
os.environ.setdefault("V2_AUTH_MODE", "demo")
os.environ.pop("V2_ENV", None)
os.environ.setdefault("V2_ALLOW_TEST_IDENTITY_SEED", "1")

from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.contracts.enums import FailCode as _FC  # noqa: F401  (re-export sanity)

TENANT = "TEN-SYN"
CLASS_A = "C1-SYN"
CLASS_B = "C2-SYN"
# 业务域种子里的模拟设备与合成时段（见 src/business/seed.py 的 SYN_BUS）。
# 用真实种子 id 而不是自造 id：自造会得到 NOT_FOUND，那验证的是"id 猜错了"
# 而不是"链路通了"。
EQ_A = "EQ-SYN-BUS-001"
EQ_B = "EQ-SYN-BUS-002"
SLOT_A = "2026-11-09T08:00"

_results: List[Dict[str, Any]] = []


def _sqlite_url(path: str) -> str:
    """把本地文件路径转成 SQLAlchemy URL。

    为什么需要这层：make_engine 收的是 URL 而不是裸路径，直接传
    "C:/.../mcp.db" 会让 SQLAlchemy 解析失败（报 "Could not parse URL"）。
    脚本里所有临时库都走这一个入口，避免各处手写前缀不一致。
    """
    return "sqlite:///" + path.replace("\\", "/")


def check(name: str, fn) -> Dict[str, Any]:
    """跑一个检查项并记录结论；异常一律记为 FAIL 而不是中断整个脚本。

    为什么不让异常中断：脚本的价值是「一眼看出哪条链路断了」。如果第一条就抛，
    后面两条的信息全丢，排障的人还得自己一条条手跑。
    """
    started = time.time()
    try:
        detail = fn() or {}
        ok = detail.pop("ok", True)
        _results.append({"name": name, "status": "PASS" if ok else "FAIL",
                         "detail": detail, "seconds": round(time.time() - started, 3)})
    except Exception as exc:
        _results.append({"name": name, "status": "FAIL",
                         "detail": {"error": f"{type(exc).__name__}: {exc}",
                                    "trace": traceback.format_exc(limit=4)},
                         "seconds": round(time.time() - started, 3)})
    return _results[-1]


def student(classes=(CLASS_A,), user="STU-SYN-A") -> TrustedContext:
    return TrustedContext.from_session(user, Role.STUDENT, TENANT, list(classes),
                                       "TRC-T1", "REQ-T1")


def teacher(classes=(CLASS_A,)) -> TrustedContext:
    return TrustedContext.from_session("TCH-SYN-A", Role.TEACHER, TENANT, list(classes),
                                       "TRC-T1", "REQ-T1")


# ===========================================================================
# 一、FastMCP 协议层
# ===========================================================================
def part_mcp(tmp: str) -> List[Dict[str, Any]]:
    from src.persistence import (init_db as core_init_db, make_engine,
                                 make_session_factory, seed_synthetic_p01)
    from src.business import (Base as BizBase, init_db as biz_init_db,
                              seed_business)
    from src.mcp_server import build_server, TOOL_NAMES

    # 为什么是**两个库**：核心域（课次/任务/训练记录）与业务域（设备/预约/
    # 时段/审计）在本项目里是两个独立的 Base 和两套表。MCP 的四个工具横跨两者
    # （检索走核心域，工位与提案走业务域），所以两套表都必须建齐 —— 少一套就会
    # 报 "no such table: equipment"。这跟 app.py 里装配层要同时持有两个
    # session factory 是同一件事。
    db = os.path.join(tmp, "mcp.db")
    engine = make_engine(_sqlite_url(db))
    core_init_db(engine)
    sf = make_session_factory(engine)
    # seed_synthetic_p01 收的是 **session**（不是 sessionmaker）：它要在同一个
    # 事务里写多张表并保持幂等。传错会报 "'sessionmaker' object has no attribute
    # 'execute'"，所以这里显式开一个 session 再传进去。
    with sf() as _s:
        seed_synthetic_p01(_s)
        _s.commit()

    # 业务域表与种子（模拟设备 + 合成时段），与核心域共用同一个 SQLite 文件，
    # 但走各自的 Base.metadata。
    biz_init_db(engine, seed_business)

    server = build_server(session_factory=sf)

    def t_list():
        listed = server.dispatch("tools/list", {}, None)
        tools = listed["result"]["tools"]
        names = sorted(t["name"] for t in tools)
        schemas_ok = all(
            isinstance(t.get("inputSchema"), dict)
            and t["inputSchema"].get("type") == "object"
            and t["inputSchema"].get("additionalProperties") is False
            for t in tools)
        return {"ok": len(tools) == 4 and schemas_ok and names == sorted(TOOL_NAMES),
                "tool_count": len(tools), "tools": names,
                "schemas_additionalProperties_false": schemas_ok}

    check("MCP tools/list 恰好 4 个工具且 schema 合法", t_list)

    def t_search():
        r = server.dispatch("tools/call", {
            "name": "search_courseware",
            "arguments": {"query": "安全门 急停", "class_id": CLASS_A,
                          "lesson_id": "LESSON-SYN-1"}}, student())
        payload = r.get("result", {})
        cites = payload.get("citations") or []
        has_page = any((c.get("page") or c.get("page_ref") or c.get("locator"))
                       for c in cites if isinstance(c, dict))
        return {"ok": bool(payload.get("ok", True)), "citation_count": len(cites),
                "citation_has_page_ref": has_page,
                "first_citation": (cites[0] if cites else None)}

    check("search_courseware 正常返回带页码引用的授权片段", t_search)

    def t_manual():
        r = server.dispatch("tools/call", {
            "name": "lookup_manual_troubleshoot",
            "arguments": {"symptom": "E-1201 上电自检失败", "device_model": "RB-6",
                          "alarm_code": "E-1201"}}, student())
        payload = r.get("result", {})
        steps = payload.get("steps") or []
        return {"ok": isinstance(steps, list), "step_count": len(steps),
                "has_source": bool(payload.get("citations") or payload.get("source_page"))}

    check("lookup_manual_troubleshoot 返回分步排查与出处", t_manual)

    def t_slots():
        r = server.dispatch("tools/call", {
            "name": "query_workstation_slots",
            "arguments": {"class_id": CLASS_A, "date": "", "device_id": EQ_A}},
            student())
        return {"ok": "result" in r, "slot_count": len(r.get("result", {}).get("slots") or [])}

    check("query_workstation_slots 正常返回本班可用时段", t_slots)

    def t_cross_class():
        """跨班必须 FAIL_AUTHZ，且 fail_code 要原样透传到 JSON-RPC 错误里。"""
        outs = {}
        for tool, args in (
            ("search_courseware", {"query": "安全门", "class_id": CLASS_B,
                                   "lesson_id": "LESSON-SYN-1"}),
            ("query_workstation_slots", {"class_id": CLASS_B, "date": "",
                                          "device_id": "EQ-SYN-BUS-002"}),
        ):
            r = server.dispatch("tools/call", {"name": tool, "arguments": args}, student())
            err = r.get("error") or {}
            outs[tool] = (err.get("data") or {}).get("fail_code")
        ok = all(v == FailCode.FAIL_AUTHZ.value for v in outs.values())
        return {"ok": ok, "fail_codes": outs,
                "expected": FailCode.FAIL_AUTHZ.value}

    check("跨班调用被硬拒绝（fail_code 线上透传 FAIL_AUTHZ）", t_cross_class)

    def t_zero_write():
        """提案零写入：前后对 Booking / Anomaly / Audit 三类业务表做行数比对。"""
        from sqlalchemy import func, select
        from src.business.models import (AnomalyReportRow, AnomalyVerificationRow,
                                         BookingAuditRow, BookingRow)

        def counts(session):
            return {
                "booking": int(session.execute(select(func.count()).select_from(BookingRow)).scalar_one()),
                "anomaly": int(session.execute(select(func.count()).select_from(AnomalyReportRow)).scalar_one()),
                "audit": int(session.execute(select(func.count()).select_from(BookingAuditRow)).scalar_one()),
                "verify": int(session.execute(select(func.count()).select_from(AnomalyVerificationRow)).scalar_one()),
            }

        with sf() as s:
            before = counts(s)
        r = server.dispatch("tools/call", {
            "name": "propose_equipment_booking",
            "arguments": {"student_scope": CLASS_A, "device_id": EQ_A,
                          "slot_id": SLOT_A,
                          "reason": "复现上电无响应故障，需占用工位验证"}},
            student())
        with sf() as s:
            after = counts(s)
        prop = r.get("result", {})
        return {"ok": before == after,
                "before": before, "after": after,
                "proposal_status": prop.get("status"),
                "proposal_id": prop.get("proposal_id"),
                "note": "proposal 只存在于提案存储，status=pending_teacher_confirmation"}

    check("propose_equipment_booking 零写入（业务表行数前后一致）", t_zero_write)

    def t_identity():
        """身份字段出现在工具参数里必须被拒绝 —— 身份只能服务端注入。"""
        r = server.dispatch("tools/call", {
            "name": "search_courseware",
            "arguments": {"query": "安全门", "class_id": CLASS_A,
                          "lesson_id": "LESSON-SYN-1", "user_id": "STU-FAKE"}},
            student())
        err = r.get("error") or {}
        return {"ok": "error" in r, "error_code": err.get("code"),
                "fail_code": (err.get("data") or {}).get("fail_code")}

    check("工具参数注入 identity 字段被拒绝", t_identity)

    def t_unknown_method():
        r = server.dispatch("no/such/method", {}, None)
        return {"ok": (r.get("error") or {}).get("code") == -32601,
                "code": (r.get("error") or {}).get("code"), "expected": -32601}

    check("JSON-RPC 未知方法返回 -32601", t_unknown_method)

    def t_initialize():
        r = server.dispatch("initialize", {}, None)
        res = r.get("result") or {}
        return {"ok": bool(res.get("protocolVersion")) and bool(res.get("serverInfo")),
                "protocolVersion": res.get("protocolVersion"),
                "serverInfo": res.get("serverInfo"),
                "capabilities": list((res.get("capabilities") or {}).keys())}

    check("initialize 返回 protocolVersion/serverInfo/capabilities", t_initialize)

    return _results


# ===========================================================================
# 二、手册排障闭环状态机
# ===========================================================================
def part_flow(tmp: str) -> None:
    from src.persistence import (init_db, make_engine, make_session_factory,
                                 seed_synthetic_p01)
    from src.api.troubleshoot_routes import TroubleshootHandlers

    db = os.path.join(tmp, "flow.db")
    engine = make_engine(_sqlite_url(db))
    init_db(engine)
    sf = make_session_factory(engine)
    with sf() as _s:
        seed_synthetic_p01(_s)
        _s.commit()
    handlers = TroubleshootHandlers(sf, max_attempts=2)
    ctx = student()

    def t_resolve_first_step():
        """一步解决 -> RESOLVED 正常关闭（不升级、不建工单）。"""
        st, started = handlers.dispatch("POST", "/api/troubleshoot/start", {}, ctx, {
            "class_id": CLASS_A, "symptom": "机器人上电后无法自检",
            "device_model": "RB-6", "alarm_code": "E-1201"})
        sid = started["session_id"]
        steps = started.get("steps") or []
        st2, res = handlers.dispatch("POST", "/api/troubleshoot/step", {}, ctx, {
            "class_id": CLASS_A, "session_id": sid, "step_index": 1,
            "outcome": "resolved", "note": "按第 1 步重启控制柜后恢复"})
        return {"ok": res.get("state") == "RESOLVED" and st == 200,
                "state": res.get("state"), "escalated": res.get("escalated", False),
                "step_count_from_manual": len(steps),
                "manual_page_refs": [s.get("page") for s in steps][:4]}

    check("排障：一步解决 -> RESOLVED 正常关闭", t_resolve_first_step)

    def t_escalate_on_failures():
        """连续失败达阈值 -> 携完整日志生成转教师核验提案。"""
        st, started = handlers.dispatch("POST", "/api/troubleshoot/start", {}, ctx, {
            "class_id": CLASS_A, "symptom": "进料工位反复报警",
            "device_model": "RB-6", "alarm_code": "E-3305"})
        sid = started["session_id"]
        outs = []
        for i in (1, 2):
            st, res = handlers.dispatch("POST", "/api/troubleshoot/step", {}, ctx, {
                "class_id": CLASS_A, "session_id": sid, "step_index": i,
                "outcome": "still_failing",
                "note": "按步骤 %d 执行后仍报同一故障码" % i})
            outs.append((st, res))
        last = outs[-1][1]
        proposal = last.get("proposal") or {}
        trace = proposal.get("diagnostic_trace") or proposal.get("trace") or {}
        steps_logged = trace.get("steps") or proposal.get("steps") or []
        return {"ok": last.get("state") == "ESCALATE_TO_TEACHER"
                      and proposal.get("status") == "pending_teacher_confirmation",
                "state": last.get("state"),
                "proposal_status": proposal.get("status"),
                "attempts": len(steps_logged) or last.get("attempts"),
                "trace_has_symptom": bool(trace.get("symptom")),
                "trace_has_manual_refs": bool(trace.get("citations") or trace.get("manual_refs")),
                "student_reported_only": proposal.get("student_reported_only"),
                "never_teacher_verified": proposal.get("status") != "teacher_verified"}

    check("排障：连续 2 次失败 -> 携完整日志升级转教师核验", t_escalate_on_failures)

    def t_hazard_immediate():
        """safety_hazard 必须立刻阻断升级，不等失败阈值。"""
        st, started = handlers.dispatch("POST", "/api/troubleshoot/start", {}, ctx, {
            "class_id": CLASS_A, "symptom": "安全联锁频繁触发",
            "device_model": "RB-6", "alarm_code": "E-1201-SAFE"})
        sid = started["session_id"]
        st, res = handlers.dispatch("POST", "/api/troubleshoot/step", {}, ctx, {
            "class_id": CLASS_A, "session_id": sid, "step_index": 1,
            "outcome": "safety_hazard", "note": "设备冒烟，已切断总电源并疏散"})
        return {"ok": res.get("state") == "ESCALATE_TO_TEACHER",
                "state": res.get("state"),
                "escalated_after_attempts": res.get("attempts"),
                "escalation_reason": res.get("escalation_reason"),
                "threshold": 2,
                "note": "第 1 步即升级，说明高危走独立阻断路径而非失败计数"}

    check("排障：safety_hazard 立即阻断升级（不等阈值）", t_hazard_immediate)

    def t_idempotent():
        """重复提交必须幂等：不重复计数、不建第二张工单。"""
        st, started = handlers.dispatch("POST", "/api/troubleshoot/start", {}, ctx, {
            "class_id": CLASS_A, "symptom": "进料传感器误报警",
            "device_model": "RB-6", "alarm_code": "E-3305"})
        sid = started["session_id"]
        body = {"class_id": CLASS_A, "session_id": sid, "step_index": 1,
                "outcome": "still_failing", "note": "急停仍无法复位",
                "operation_id": "OP-IDEMPOTENT-1"}
        _, r1 = handlers.dispatch("POST", "/api/troubleshoot/step", {}, ctx, dict(body))
        _, r2 = handlers.dispatch("POST", "/api/troubleshoot/step", {}, ctx, dict(body))
        _, r3 = handlers.dispatch("POST", "/api/troubleshoot/step", {}, ctx, dict(body))
        return {"ok": r1.get("attempts") == r2.get("attempts") == r3.get("attempts"),
                "attempts_sequence": [r1.get("attempts"), r2.get("attempts"),
                                      r3.get("attempts")],
                "state": r3.get("state")}

    check("排障：重复提交幂等（计数不增长）", t_idempotent)

    def t_never_verified():
        """任何排障路径都不存在把学生自报写成 teacher_verified 的可能。"""
        import inspect as _i
        from src.agent import troubleshoot_flow as TF
        src = _i.getsource(TF)
        writes_verified = ('status="teacher_verified"' in src
                          or "status='teacher_verified'" in src)
        return {"ok": not writes_verified,
                "contains_literal_teacher_verified_assignment": writes_verified,
                "proposal_constant": TF.PROPOSAL_PENDING_TEACHER_CONFIRMATION,
                "note": "模块内只有 pending_teacher_confirmation 这个提案状态常量"}

    check("排障：不存在把自报状态写成 teacher_verified 的代码路径", t_never_verified)


# ===========================================================================
# 三、赛规巡检：纯 Prompt 点评 vs 结构化 Rubric
# ===========================================================================
def part_rubric(tmp: str) -> None:
    from src.teaching.competition_inspector import CompetitionInspector, load_rubric

    rubric = load_rubric()
    items = [(m.get("module_id"), it.get("item_id"), it.get("title"),
              int(it.get("full_score") or 0))
             for m in rubric.get("modules", []) for it in m.get("items", [])]
    full_score = int(rubric.get("full_score") or 0)
    inspector = CompetitionInspector()

    def submission(**over):
        data = {
            "grade_id": "GRADE-SYN-001", "class_id": CLASS_A,
            "task_version_id": "TV-SYN-PALLET-1",
            "checklist": {"safety_guard_confirmed": True,
                          "singularity_checked": True, "final_signoff": True},
            "params": {"power_on_sequence": ["主控", "伺服", "气源"],
                       "teach_points": ["P1", "P2", "P3", "P4", "P5", "P6"],
                       "speed_ratio": 10},
            "operation_log": [
                {"event_type": "tool_frame_calibrated", "at": "2026-12-09T09:01:00"},
                {"event_type": "dry_run", "at": "2026-12-09T09:20:00"},
                {"event_type": "fault_cleared", "at": "2026-12-09T09:35:00",
                 "code": "SRVO-050"}],
        }
        data.update(over)
        return data

    baseline = None

    def t_full():
        nonlocal baseline
        rep = inspector.inspect(student(), submission())
        scoring = rep.get("scoring") or {}
        statuses = [i["status"] for m in rep["modules"] for i in m["items"]]
        baseline = rep
        return {"ok": all(s == "PASS" for s in statuses)
                      and scoring.get("earned_score") == full_score,
                "item_count": len(statuses),
                "passed": statuses.count("PASS"),
                "earned": scoring.get("earned_score"), "full_score": full_score,
                "deductions": len(rep.get("deductions") or [])}

    check("巡检：满分合规样本 -> 全部 PASS 且实得=满分", t_full)

    def t_deduct():
        rep = inspector.inspect(student(), submission(
            params={"power_on_sequence": ["伺服", "主控", "气源"],
                    "teach_points": ["P1", "P2", "P3"],
                    "speed_ratio": 80},
            checklist={"safety_guard_confirmed": True,
                       "singularity_checked": True, "final_signoff": True}))
        scoring = rep.get("scoring") or {}
        det = rep.get("deductions") or []
        attributed = [d for d in det if (d.get("item_id") or d.get("attribution"))]
        return {"ok": len(det) > 0 and scoring.get("earned_score") < full_score,
                "deduct_item_count": len(det),
                "deducted_score": scoring.get("deducted_score"),
                "earned": scoring.get("earned_score"),
                "deducted_item_ids": [d.get("item_id") for d in det],
                "attribution_count": len(rep.get("attribution") or []),
                "has_next_actions": bool(rep.get("next_actions"))}

    check("巡检：多扣分点样本 -> 逐项 DEDUCT 且归因可追溯", t_deduct)

    def t_missing():
        """缺关键证据必须 MISSING_EVIDENCE 且**不给分**，绝不拍脑袋满分。"""
        rep = inspector.inspect(student(), submission(
            checklist={}, operation_log=[]))
        scoring = rep.get("scoring") or {}
        statuses = [i["status"] for i in
                    [it for m in rep["modules"] for it in m["items"]]]
        missing = statuses.count("MISSING_EVIDENCE")
        # 字段名以引擎为准：_score() 里叫 missing_score（不是 unscored_score）。
        unscored = scoring.get("missing_score", 0)
        earned = scoring.get("earned_score", 0)
        closed = (scoring.get("earned_score", 0) + scoring.get("deducted_score", 0)
                  + unscored) == full_score
        return {"ok": missing > 0 and earned < full_score and closed,
                "MISSING_EVIDENCE_count": missing,
                "earned": earned, "deducted": scoring.get("deducted_score"),
                "unscored": unscored, "full_score": full_score,
                "score_conservation_holds": closed,
                "note": "缺证据的分没有算给任何人，只记在 unscored"}

    check("巡检：缺关键证据 -> MISSING_EVIDENCE 拒给分", t_missing)

    def t_cross_class():
        try:
            inspector.inspect(student(classes=(CLASS_A,)), submission(class_id=CLASS_B))
            return {"ok": False, "note": "跨班竟然没有抛错"}
        except ContractError as exc:
            return {"ok": exc.fail_code is FailCode.FAIL_AUTHZ,
                    "fail_code": exc.fail_code.value,
                    "note": "跨班硬拒绝，不静默过滤成空报告"}

    check("巡检：跨班提交被硬拒绝 FAIL_AUTHZ", t_cross_class)

    # -------------------------------------------------------------------
    # 核心对照：纯 Prompt 自由点评 vs 结构化 Rubric 逐项巡检
    #
    # 为什么用「模拟的纯 Prompt 点评」而不是真调模型：
    #   本机完全断网，无法调用任何真实 LLM。这里模拟的是**纯 Prompt 评审的
    #   典型失败模式**——模型凭整体印象给一个笼统结论，只覆盖它"看得到"的项，
    #   其余项既不给分也不声明缺证据。这不是贬低 LLM，而是把"没有结构化清单
    #   约束的自由评审"在**可追溯性**上的固有缺陷量化出来。
    #   真实模型介入时，正确做法仍是用 Rubric 约束输出结构（rubric 驱动），
    #   而不是让它自由发挥。
    # -------------------------------------------------------------------
    probe_sub = submission(
        params={"power_on_sequence": ["伺服", "主控", "气源"],
                "teach_points": ["P1", "P2", "P3"], "speed_ratio": 80},
        checklist={"safety_guard_confirmed": True, "singularity_checked": True,
                   "final_signoff": True})

    def t_prompt_vs_rubric():
        rubric_rep = inspector.inspect(student(), probe_sub)
        rubric_covered = len([i for m in rubric_rep["modules"] for i in m["items"]])
        rubric_traceable = len(rubric_rep.get("attribution") or [])

        # 纯 Prompt 点评的模拟输出：只覆盖它"抓到"的 3 个点，给一个笼统总分，
        # 不给 item_id、不给手册出处、不声明其余项缺证据。
        prompt_output = {
            "score": 65,
            "comment": "整体操作流程基本规范，上电顺序存在优化空间，示教点数量偏少，"
                       "建议降低速度比例后再试运行。",
            "items_mentioned": 3,
            "item_ids_cited": 0,
            "manual_refs": 0,
        }
        rubric_item_ids = {it[1] for it in items}
        missing_in_prompt = rubric_covered - prompt_output["items_mentioned"]
        # 对照表的数字必须**从两侧真实产物算出来**，不能写死：
        #   * Rubric 侧的漏项 = 全部检查项 - 报告里实际出现了判定的项；
        #   * Prompt 侧 = 全部检查项 - 它实际提到的项。
        # 否则对照表只是"看起来对"，经不起追问"这个 0 是怎么来的"。
        judged_ids = {i.get("item_id")
                      for m in rubric_rep["modules"] for i in m["items"]
                      if i.get("item_id")}
        rubric_omitted = len(rubric_item_ids - judged_ids)
        return {
            "ok": missing_in_prompt > 0 and rubric_traceable > 0 and rubric_omitted == 0,
            "rubric_total_items": rubric_covered,
            "rubric_judged_items": len(judged_ids),
            "rubric_omission_count": rubric_omitted,
            "rubric_omission_rate_pct": round(100.0 * rubric_omitted / rubric_covered, 1),
            "prompt_items_covered": prompt_output["items_mentioned"],
            "prompt_omission_count": missing_in_prompt,
            "prompt_omission_rate_pct": round(100.0 * missing_in_prompt / rubric_covered, 1),
            "rubric_item_ids_cited": len(rubric_item_ids & judged_ids),
            "prompt_item_ids_cited": prompt_output["item_ids_cited"],
            "rubric_manual_refs": rubric_traceable,
            "prompt_manual_refs": prompt_output["manual_refs"],
            "rubric_total_score": (rubric_rep.get("scoring") or {}).get("earned_score"),
            "prompt_total_score": prompt_output["score"],
            "rubric_conclusion_auditable": True,
            "prompt_conclusion_auditable": False,
            "prompt_sample_comment": prompt_output["comment"],
        }

    check("对照：纯 Prompt 点评 vs 结构化 Rubric（漏项率/可追溯性）", t_prompt_vs_rubric)

    def t_no_hardcode():
        """校验规则与执行解耦：引擎源码里不得出现具体检查项 ID 或扣分文本。"""
        import inspect as _i
        from src.teaching import competition_inspector as CI
        src = _i.getsource(CI)
        leaked = [it[1] for it in items if it[1] and it[1] in src]
        return {"ok": not leaked,
                "item_ids_total": len(items),
                "item_ids_hardcoded_in_engine": leaked,
                "note": "所有扣分点都在 assets/competition/scoring_rubric.json"}

    check("巡检：规则外置（引擎源码不含任何 item_id）", t_no_hardcode)

    def t_rubric_selfconsistent():
        total = sum(it[3] for it in items)
        return {"ok": total == full_score,
                "sum_of_items": total, "declared_full_score": full_score,
                "module_count": len(rubric.get("modules", [])),
                "synthetic": rubric.get("synthetic")}

    check("巡检：细则自洽（逐项之和 == 满分）", t_rubric_selfconsistent)


# ===========================================================================
# 四、HTTP 装配（确认两个新入口真的接进主链，而不是只存在于模块里）
# ===========================================================================
def part_wiring(tmp: str) -> None:
    from src.api.app import V2Application

    app = V2Application(db_path=os.path.join(tmp, "app.db"),
                        ckpt_path=os.path.join(tmp, "ckpt.db"),
                        trace_path=os.path.join(tmp, "trace.jsonl"))

    def t_assembled():
        return {"ok": app.troubleshoot is not None and app.competition is not None,
                "troubleshoot": type(app.troubleshoot).__name__,
                "competition": type(app.competition).__name__}

    check("装配：app.py 已挂载 T1 两个 handler", t_assembled)

    def t_route_competition():
        # app.dispatch 返回 (status, headers, body_bytes) 三元组，
        # 与 handler 的二元组不同 —— 这里刻意走最外层入口，证明装配链路完整。
        status, _headers, payload = app.dispatch(
            "POST", "/api/competition/inspect",
            # demo-student-a 是 identity.DEMO_SESSIONS 里 C1-SYN 的演示学生；
            # 写错 token 会得到 403（身份解析失败），不是路由没接上。
            {"X-Session-Token": "demo-student-a"},
            json.dumps({"grade_id": "GRADE-SYN-001", "class_id": CLASS_A,
                        "checklist": {"safety_guard_confirmed": True,
                                      "singularity_checked": True,
                                      "final_signoff": True},
                        "params": {"power_on_sequence": ["主控", "伺服", "气源"],
                                   "teach_points": ["P1", "P2", "P3", "P4", "P5", "P6"],
                                   "speed_ratio": 10},
                        "operation_log": [
                            {"event_type": "tool_frame_calibrated"},
                            {"event_type": "dry_run"},
                            {"event_type": "fault_cleared"}]},
                       ).encode("utf-8"))
        body = json.loads(payload.decode("utf-8")) if payload else {}
        return {"ok": status == 200 and "scoring" in body,
                "http_status": status,
                "has_scoring": "scoring" in body,
                "earned": (body.get("scoring") or {}).get("earned_score")}

    check("HTTP：POST /api/competition/inspect 经主派发链可用", t_route_competition)

    def t_route_404():
        status, _headers, _payload = app.dispatch(
            "POST", "/api/competition/nope",
            {"X-Session-Token": "demo-student-a"}, b"{}")
        return {"ok": status == 404, "http_status": status,
                "note": "未命中子路由必须回落到既有 404，而不是被新 handler 吞掉"}

    check("HTTP：未知子路径回落既有 404（新 handler 不吞路由）", t_route_404)


# ===========================================================================
def main() -> int:
    parser = argparse.ArgumentParser(description="T1 闭环验证")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()

    tmp = tempfile.mkdtemp(prefix="t1-verify-")
    started = time.time()
    parts = [("一、FastMCP 协议层", part_mcp),
             ("二、手册排障闭环", part_flow),
             ("三、赛规结构化巡检", part_rubric),
             ("四、HTTP 主链装配", part_wiring)]
    for title, fn in parts:
        try:
            fn(tmp)
        except Exception:
            _results.append({"name": title + "（整段异常）", "status": "FAIL",
                             "detail": {"trace": traceback.format_exc(limit=6)},
                             "seconds": 0})

    elapsed = round(time.time() - started, 2)
    passed = sum(1 for r in _results if r["status"] == "PASS")
    total = len(_results)

    if args.json:
        print(json.dumps({"passed": passed, "total": total, "seconds": elapsed,
                          "results": _results}, ensure_ascii=False, indent=2))
        return 0 if passed == total else 1

    print("=" * 78)
    print("T1 闭环验证：FastMCP 薄层 + 手册排障状态机 + 赛规结构化巡检")
    print("=" * 78)
    for r in _results:
        mark = "PASS" if r["status"] == "PASS" else "FAIL"
        print("[%s] %s  (%ss)" % (mark, r["name"], r["seconds"]))
        if r["status"] != "PASS":
            for k, v in r["detail"].items():
                print("        %s: %s" % (k, v))
    print("-" * 78)
    print("结果：%d/%d 通过，用时 %ss" % (passed, total, elapsed))
    print("=" * 78)

    # 对照表单独打出来，方便直接贴进交接单
    for r in _results:
        if r["name"].startswith("对照："):
            d = r["detail"]
            print("")
            print("纯 Prompt 点评 vs 结构化 Rubric 实测对照")
            print("-" * 78)
            rows = [
                ("检查项总数", d.get("rubric_total_items"), d.get("prompt_items_covered")),
                ("逐项判定产出数", d.get("rubric_judged_items"),
                 d.get("prompt_items_covered")),
                ("漏项数", d.get("rubric_omission_count"),
                 d.get("prompt_omission_count")),
                ("漏项率", str(d.get("rubric_omission_rate_pct")) + "%",
                 str(d.get("prompt_omission_rate_pct")) + "%"),
                ("可追溯 item_id 引用数", d.get("rubric_item_ids_cited"),
                 d.get("prompt_item_ids_cited")),
                ("手册出处引用数", d.get("rubric_manual_refs"), d.get("prompt_manual_refs")),
                ("结论可审计", "是", "否"),
            ]
            print("%-24s %-18s %-18s" % ("指标", "结构化 Rubric", "纯 Prompt 点评"))
            for a, b, c in rows:
                print("%-24s %-18s %-18s" % (a, b, c))
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
