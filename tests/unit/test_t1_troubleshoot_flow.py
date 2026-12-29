# -*- coding: utf-8 -*-
"""T1 子任务 B：手册排障闭环状态机 + HTTP 接入的单测。

覆盖验收点：
  * 一步解决 -> RESOLVED 正常关闭
  * 连续失败达阈值 -> 自动升级，提案含完整排查日志 + 手册页码引用
  * safety_hazard -> 立即阻断升级（不等阈值）
  * 重复提交幂等（不重复计数、不重复建提案）
  * 提案状态恒为 pending_teacher_confirmation，绝不是 teacher_verified
另外钉子（契约红线）：
  * 跨班 FAIL_AUTHZ，不是静默空结果
  * body 出现 IDENTITY_FIELDS -> 拒绝
  * 手册查不到 -> 明确 NOT_FOUND，不编造页码
  * 阈值可配置（配置生效，且非法值被拒绝）

手册语料说明：本机断网，真实厂商手册不可得，`SyntheticManualIndex` 是
**合成手册**（条目与页码均为演示用编造值）。因此断言只钉「引用存在且页码来自
检索结果」，不冒充真实手册页码。
"""
import pytest
from sqlalchemy import func, select

from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.persistence.db import Base, make_engine, make_session_factory
from src.agent.troubleshoot_flow import (
    DEFAULT_MAX_ATTEMPTS, PROPOSAL_PENDING_TEACHER_CONFIRMATION,
    STATE_ESCALATED, STATE_RESOLVED, STATE_VERIFY_STEP,
    TroubleshootFlow, TroubleshootProposalRow, TroubleshootSessionRow, TroubleshootStepRow,
)
from src.api.troubleshoot_routes import TroubleshootHandlers

TENANT = "TEN-SYN"
C1 = "CLASS-SYN-B"
C2 = "CLASS-SYN-OTHER"
STU = "stu-syn-b"
ALARM = "E-1201"


def ctx(user=STU, role="student", classes=(C1,)):
    return TrustedContext.from_session(user, role, TENANT, list(classes),
                                       "TRC-T1B", "REQ-T1B")


@pytest.fixture()
def flow():
    """每个测试独占内存库（StaticPool），只建核心域表。"""
    eng = make_engine()
    sf = make_session_factory(eng)
    Base.metadata.create_all(eng)
    return {"flow": TroubleshootFlow(sf), "sf": sf, "eng": eng}


def start(flow, c=ctx(), **kw):
    p = {"class_id": C1, "symptom": "设备上电后报警", "alarm_code": ALARM}
    p.update(kw)
    return flow.start(c, **p)


def refs_of(started):
    return [started["steps"][0]["manual_ref"]]


def counts(sf):
    with sf() as s:
        return (
            int(s.execute(select(func.count(TroubleshootSessionRow.id))).scalar_one()),
            int(s.execute(select(func.count(TroubleshootStepRow.id))).scalar_one()),
            int(s.execute(select(func.count(TroubleshootProposalRow.id))).scalar_one()),
        )


# ---------------------------------------------------------------------------
# 1) INTAKE：带页码引用的分步清单
# ---------------------------------------------------------------------------
def test_reused_key_cannot_hide_a_hazard_or_overwrite_the_original_step(flow):
    service = flow["flow"]
    sid = start(service)["session_id"]
    service.submit_step(ctx(), C1, sid, 1, "still_failing", operation_id="same")
    service.submit_step(ctx(), C1, sid, 1, "safety_hazard", operation_id="same")
    view = service.submit_step(ctx(), C1, sid, 2, "resolved")
    assert view["state"] == STATE_ESCALATED
    assert [s["outcome"] for s in view["steps"]] == ["still_failing"]
    assert view["proposal"]["detail"]["hazard_report"]["outcome"] == "safety_hazard"


@pytest.mark.parametrize("symptom, pages", [
    ("报E-1201-SAFE", [58]), ("E-1201和E-3305", []), ("E-12010", []),
])
def test_citation_requires_unambiguous_code(flow, symptom, pages):
    reply = start(flow["flow"], symptom=symptom, alarm_code="")
    assert [ref["page"] for ref in reply["citations"]] == pages


def test_start_returns_steps_with_manual_page_refs(flow):
    flow = flow["flow"]
    started = start(flow)
    assert started["state"] == STATE_VERIFY_STEP
    assert started["found"] is True
    assert len(started["steps"]) >= 1
    # 每一步都必须带手册引用，否则「分步清单」无法回溯到手册。
    for step in started["steps"]:
        assert step["manual_ref"]["page"] == 42
        assert step["manual_ref"]["locator"] == "p.42"
        # 合成标记必须一路带出去，禁止冒充真实厂商手册。
        assert step["manual_ref"]["synthetic"] is True
    assert started["manual_is_synthetic"] is True


def test_start_unknown_alarm_is_NOT_FOUND_and_never_fabricates_pages(flow):
    flow = flow["flow"]
    out = start(flow, alarm_code="E-9999", symptom="说不清的现象")
    assert out["state"] == "NOT_FOUND"
    assert out["found"] is False
    # 找不到就是空清单 + 空引用，绝不编造页码凑答案。
    assert out["steps"] == []
    assert out["citations"] == []


# ---------------------------------------------------------------------------
# 2) 一步解决 -> RESOLVED
# ---------------------------------------------------------------------------
def test_single_step_resolved_closes_normally(flow):
    flow, sf = flow["flow"], flow["sf"]
    started = start(flow)
    sid = started["session_id"]
    out = flow.submit_step(ctx(), C1, sid, 1, "resolved", note="重启后自检通过",
                           operation_id="OP-R1", manual_refs=refs_of(started))
    assert out["state"] == STATE_RESOLVED
    assert out["proposal"] is None          # 解决就不该产生工单
    assert out["consecutive_failures"] == 0
    # 状态持久化：重新读回仍是 RESOLVED（模拟学生刷新/重连）。
    again = flow.get_state(ctx(), sid)
    assert again["state"] == STATE_RESOLVED


# ---------------------------------------------------------------------------
# 3) 连续失败达阈值 -> 自动升级 + 完整轨迹
# ---------------------------------------------------------------------------
def test_consecutive_failures_hit_threshold_escalates_with_full_trace(flow):
    flow, sf = flow["flow"], flow["sf"]
    assert flow.max_attempts == DEFAULT_MAX_ATTEMPTS == 2
    started = start(flow)
    sid, refs = started["session_id"], refs_of(started)

    first = flow.submit_step(ctx(), C1, sid, 1, "still_failing", note="电源灯仍红",
                             operation_id="OP-F1", manual_refs=refs)
    assert first["state"] == STATE_VERIFY_STEP      # 未达阈值，不升级
    assert first["consecutive_failures"] == 1
    assert first["proposal"] is None

    second = flow.submit_step(ctx(), C1, sid, 2, "still_failing", note="自检码仍是 E-1201",
                              operation_id="OP-F2", manual_refs=refs)
    assert second["state"] == STATE_ESCALATED
    assert second["consecutive_failures"] == 2

    proposal = second["proposal"]
    assert proposal is not None
    detail = proposal["detail"]
    # 轨迹必须完整：两步都在，且每步带反馈日志与手册引用页码。
    assert len(detail["trace"]) == 2
    assert [t["outcome"] for t in detail["trace"]] == ["still_failing", "still_failing"]
    assert detail["trace"][0]["note"] == "电源灯仍红"
    assert detail["trace"][1]["note"] == "自检码仍是 E-1201"
    assert detail["manual_pages"] == [42]
    # 症状必须原样进工单，教师才能复现现场。
    assert detail["symptom"] == "设备上电后报警"
    assert detail["alarm_code"] == ALARM
    assert detail["trigger"] == "attempts_exhausted"


def test_escalation_threshold_is_configurable():
    """阈值是配置：改成 1 时第一次失败就升级，证明没有写死在逻辑里。"""
    eng = make_engine()
    sf = make_session_factory(eng)
    Base.metadata.create_all(eng)
    flow = TroubleshootFlow(sf, max_attempts=1)
    started = start(flow)
    out = flow.submit_step(ctx(), C1, started["session_id"], 1, "still_failing",
                           operation_id="OP-C1", manual_refs=refs_of(started))
    assert out["state"] == STATE_ESCALATED
    assert out["consecutive_failures"] == 1


# ---------------------------------------------------------------------------
# 4) safety_hazard -> 立即阻断（不等阈值）
# ---------------------------------------------------------------------------
def test_safety_hazard_escalates_immediately_before_threshold(flow):
    flow = flow["flow"]
    assert flow.max_attempts == 2
    started = start(flow, alarm_code="E-1201-SAFE", symptom="联锁报警并停机")
    sid = started["session_id"]
    # 第 1 步就报高危：计数还没到 2，但必须立刻升级。
    out = flow.submit_step(ctx(), C1, sid, 1, "safety_hazard", note="现场有异响，已停机",
                           operation_id="OP-S1", manual_refs=refs_of(started))
    assert out["state"] == STATE_ESCALATED
    assert out["proposal"] is not None
    assert out["proposal"]["detail"]["trigger"] == "safety_hazard"
    # 高危不等于"失败计数达阈值"，计数保持 0，便于区分两种升级原因。
    assert out["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# 5) 幂等
# ---------------------------------------------------------------------------
def test_duplicate_submit_is_idempotent_no_double_count_no_double_proposal(flow):
    flow, sf = flow["flow"], flow["sf"]
    started = start(flow)
    sid, refs = started["session_id"], refs_of(started)
    flow.submit_step(ctx(), C1, sid, 1, "still_failing", note="n1",
                     operation_id="OP-I1", manual_refs=refs)
    before = counts(sf)

    # 同一 operation_id 重放 3 次
    for _ in range(3):
        replay = flow.submit_step(ctx(), C1, sid, 1, "still_failing", note="n1",
                                  operation_id="OP-I1", manual_refs=refs)
        assert replay["idempotent_replay"] is True
        assert replay["consecutive_failures"] == 1
        assert replay["state"] == STATE_VERIFY_STEP
    assert counts(sf) == before        # 行数一行都没多

    # 换 operation_id 重放同一步：仍不计数（step_index 唯一兜底）
    replay2 = flow.submit_step(ctx(), C1, sid, 1, "still_failing", note="n1-again",
                               operation_id="OP-I1-DIFF", manual_refs=refs)
    assert replay2["idempotent_replay"] is True
    assert replay2["consecutive_failures"] == 1
    assert counts(sf) == before


def test_duplicate_submit_after_escalation_does_not_create_second_proposal(flow):
    flow, sf = flow["flow"], flow["sf"]
    started = start(flow)
    sid, refs = started["session_id"], refs_of(started)
    flow.submit_step(ctx(), C1, sid, 1, "still_failing", operation_id="OP-E1", manual_refs=refs)
    esc = flow.submit_step(ctx(), C1, sid, 2, "still_failing", operation_id="OP-E2", manual_refs=refs)
    assert esc["state"] == STATE_ESCALATED
    first_proposal_id = esc["proposal"]["proposal_id"]
    after_escalation = counts(sf)
    assert after_escalation[2] == 1        # 恰好一张工单

    # 升级后重放同一步
    replay = flow.submit_step(ctx(), C1, sid, 2, "still_failing",
                              operation_id="OP-E2", manual_refs=refs)
    assert replay["idempotent_replay"] is True
    assert replay["proposal"]["proposal_id"] == first_proposal_id
    assert counts(sf) == after_escalation  # 不重复建提案


# ---------------------------------------------------------------------------
# 6) 提案状态：pending，绝不是 teacher_verified
# ---------------------------------------------------------------------------
def test_proposal_status_is_pending_never_teacher_verified(flow):
    flow, sf = flow["flow"], flow["sf"]
    started = start(flow)
    sid, refs = started["session_id"], refs_of(started)
    flow.submit_step(ctx(), C1, sid, 1, "still_failing", operation_id="OP-P1", manual_refs=refs)
    out = flow.submit_step(ctx(), C1, sid, 2, "still_failing", operation_id="OP-P2", manual_refs=refs)
    assert out["proposal"]["status"] == PROPOSAL_PENDING_TEACHER_CONFIRMATION
    assert out["proposal"]["status"] != "teacher_verified"
    # 载荷里必须显式标注"仅学生自报"，防止下游误读成已核验。
    assert out["proposal"]["detail"]["student_reported_only"] is True
    # 落库值同样只能是 pending（防止只在返回值上做了假）。
    with sf() as s:
        row = s.scalar(select(TroubleshootProposalRow))
    assert row.status == PROPOSAL_PENDING_TEACHER_CONFIRMATION


# ---------------------------------------------------------------------------
# 7) 授权红线
# ---------------------------------------------------------------------------
def test_cross_class_start_is_FAIL_AUTHZ_not_empty_result(flow):
    flow = flow["flow"]
    with pytest.raises(ContractError) as ei:
        flow.start(ctx(classes=(C2,)), C1, "越班排障", alarm_code=ALARM)
    # 跨班必须显式授权失败，禁止静默过滤成空结果/404。
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_cross_class_submit_step_is_FAIL_AUTHZ(flow):
    flow = flow["flow"]
    started = start(flow)
    with pytest.raises(ContractError) as ei:
        flow.submit_step(ctx(classes=(C2,)), C1, started["session_id"], 1,
                         "resolved", operation_id="OP-X")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_other_students_session_is_not_found(flow):
    """别人的会话对当前学生不可见（按不存在处理，不泄露存在性）。"""
    flow = flow["flow"]
    started = start(flow)
    other = TrustedContext.from_session("stu-other", "student", TENANT, [C1],
                                        "TRC", "REQ")
    with pytest.raises(ContractError) as ei:
        flow.submit_step(other, C1, started["session_id"], 1, "resolved")
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


# ---------------------------------------------------------------------------
# 8) 非法入参
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["fixed", "ok", "", "RESOLVED"])
def test_invalid_outcome_is_rejected(flow, bad):
    flow = flow["flow"]
    started = start(flow)
    with pytest.raises(ContractError) as ei:
        flow.submit_step(ctx(), C1, started["session_id"], 1, bad)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


# ---------------------------------------------------------------------------
# 9) HTTP 层
# ---------------------------------------------------------------------------
def handlers():
    eng = make_engine()
    sf = make_session_factory(eng)
    Base.metadata.create_all(eng)
    return TroubleshootHandlers(sf), sf


def test_dispatch_returns_none_for_unrelated_path():
    h, _ = handlers()
    assert h.dispatch("POST", "/api/booking/slots", {}, ctx(), {}) is None
    # 前缀内但未知子路径也不接管
    assert h.dispatch("POST", "/api/troubleshoot/unknown", {}, ctx(), {}) is None
    # 方法不对也不接管（避免自己拼 405 与上层口径冲突）
    assert h.dispatch("GET", "/api/troubleshoot/step", {}, ctx(), {}) is None


def test_dispatch_full_loop_start_step_state():
    h, _ = handlers()
    status, started = h.dispatch("POST", "/api/troubleshoot/start", {}, ctx(),
                                 {"class_id": C1, "symptom": "上电报警",
                                  "alarm_code": ALARM})
    assert status == 200 and started["ok"] is True
    assert started["steps"][0]["manual_ref"]["page"] == 42
    sid = started["session_id"]

    status, stepped = h.dispatch("POST", "/api/troubleshoot/step", {}, ctx(),
                                 {"class_id": C1, "session_id": sid, "step_index": 1,
                                  "outcome": "resolved", "note": "复位后正常",
                                  "operation_id": "OP-H1",
                                  "manual_refs": [started["steps"][0]["manual_ref"]]})
    assert status == 200
    assert stepped["state"] == STATE_RESOLVED

    status, state = h.dispatch("GET", "/api/troubleshoot/state", {"session_id": sid},
                               ctx(), {})
    assert status == 200
    assert state["state"] == STATE_RESOLVED
    assert state["steps"][0]["outcome"] == "resolved"


def test_dispatch_rejects_identity_fields_in_body():
    h, _ = handlers()
    for field in ("user_id", "role", "tenant_id", "class_scope_ids"):
        with pytest.raises(ContractError) as ei:
            h.dispatch("POST", "/api/troubleshoot/start", {}, ctx(),
                       {"class_id": C1, "symptom": "x", field: "forged"})
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA
        # 同时记录越权意图，审计不应只看到一半事实。
        assert ei.value.detail["also"] == FailCode.FAIL_AUTHZ.value


def test_dispatch_cross_class_is_FAIL_AUTHZ():
    h, _ = handlers()
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/troubleshoot/start", {}, ctx(classes=(C2,)),
                   {"class_id": C1, "symptom": "越班"})
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_step_receipt_checks_body_and_preserves_late_hazard():
    h, _ = handlers()
    _, started = h.dispatch("POST", "/api/troubleshoot/start", {}, ctx(),
                            {"class_id": C1, "symptom": "报警", "alarm_code": ALARM})
    def send(**changes):
        body = dict(class_id=C1, session_id=started["session_id"], step_index=1,
                    operation_id="one", outcome="resolved", note="ok")
        return h.dispatch("POST", "/api/troubleshoot/step", {}, ctx(), {**body, **changes})

    assert send()[1]["receipt"] == "accepted"
    assert send()[1]["receipt"] == "replayed"
    for change in [dict(note="different"), dict(operation_id="two"), dict(step_index=2),
                   dict(outcome="still_failing"), dict(manual_refs=[{"page": 5}])]:
        status, result = send(**change)
        assert status == 409 and result["receipt"] == "conflict"
        assert not result["idempotent_replay"] and not result["ok"]
    hazard = dict(outcome="safety_hazard", manual_refs=[{"page": 8}])
    assert send(**hazard)[1]["receipt"] == "accepted"
    assert send(**hazard)[1]["receipt"] == "replayed"
    assert send(**hazard, note="other")[0] == 409
