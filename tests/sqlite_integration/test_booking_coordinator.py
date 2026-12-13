# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P1: 自然语言预约协调层测试（真实业务服务）。

覆盖真实链路（无 mock 业务层，只有确定性种子）：
  1. 意图识别："帮我查明天下午有没有可预约的工业机器人实训工位"；
  2. 真实查询可用时段（走 BookingService.slots / 真 SQL 冲突判定）；
  3. "预约第二个时段" -> 结构化提案（不写库）；
  4. 确认 -> 落库（pending）+ 审计行；
  5. 跨班/越权/未确认不写库等安全边界；
  6. 同一时段二次提交被服务端拒绝（不信任提案）。

落点：tests/unit/test_booking_coordinator.py
"""
from __future__ import annotations

import pytest

from src.business.booking import BookingService
from src.business.booking_coordinator import (
    BookingCoordinator, SchoolRulePolicy, SYNTHETIC_RULES, BookingRule,
    INTENT_QUERY_AVAILABILITY, INTENT_SELECT_OPTION, INTENT_CONFIRM,
    INTENT_CANCEL, INTENT_UNKNOWN,
)
from src.business.db import init_db, make_engine, make_session_factory
from src.business.seed import seed_business, SYN_BUS, synthetic_contexts
from src.contracts import ContractError, FailCode

EQ1 = SYN_BUS["equipment_1"]
DATE = "2026-11-09"


@pytest.fixture()
def env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine, seed_business)
    sf = make_session_factory(engine)
    svc = BookingService(sf)
    coord = BookingCoordinator(svc)
    return {"engine": engine, "sf": sf, "svc": svc, "coord": coord,
            "ctx": synthetic_contexts()}


# ---------------------------------------------------------------------------
# 1) 意图识别（确定性，不误判即写库）
# ---------------------------------------------------------------------------
def test_intent_detection_real_utterances(env):
    c = env["coord"]
    assert c.detect_intent("帮我查明天下午有没有可预约的工业机器人实训工位") \
        == INTENT_QUERY_AVAILABILITY
    assert c.detect_intent("预约第二个时段") == INTENT_SELECT_OPTION
    assert c.detect_intent("确认") == INTENT_CONFIRM
    assert c.detect_intent("算了，取消吧") == INTENT_CANCEL
    assert c.detect_intent("今天天气怎么样") == INTENT_UNKNOWN
    assert c.detect_intent("") == INTENT_UNKNOWN


def test_parse_ordinal_and_date(env):
    c = env["coord"]
    assert c.parse_ordinal("预约第二个时段") == 2
    assert c.parse_ordinal("第 3 个") == 3
    assert c.parse_ordinal("就它吧") is None
    assert c.parse_date("2026-11-09 可以吗") == "2026-11-09"
    assert c.parse_date("明天") == ""


# ---------------------------------------------------------------------------
# 2) 真实查询可用时段
# ---------------------------------------------------------------------------
def test_query_availability_returns_real_slots(env):
    out = env["coord"].query_availability(env["ctx"]["student_a"](), EQ1, DATE)
    assert out["total_slots"] == 2
    assert out["available_count"] == 2
    assert [o["index"] for o in out["options"]] == [1, 2]
    assert out["options"][0]["time_slot"] == DATE + "T08:00"
    assert out["options"][1]["time_slot"] == DATE + "T10:00"
    # 规则必须标明来源，绝不能冒充真实校规
    assert out["rule_source"] == "synthetic"
    assert all(r["rule_source"] == "synthetic" for r in out["rules"])


def test_query_cross_class_is_fail_authz(env):
    with pytest.raises(ContractError) as ei:
        env["coord"].query_availability(env["ctx"]["student_b"](), EQ1, DATE)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_query_unknown_equipment_is_fail_not_found(env):
    with pytest.raises(ContractError) as ei:
        env["coord"].query_availability(env["ctx"]["student_a"](), "EQ-NOT-EXIST", DATE)
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


# ---------------------------------------------------------------------------
# 3) 结构化提案：不写库
# ---------------------------------------------------------------------------
def test_proposal_does_not_write(env):
    ctx = env["ctx"]["student_a"]()
    q = env["coord"].query_availability(ctx, EQ1, DATE)
    prop = env["coord"].build_proposal(ctx, equipment_id=EQ1, date=DATE,
                                       options=q["options"], ordinal=2,
                                       purpose="工业机器人实训")
    assert prop.time_slot == DATE + "T10:00"
    assert prop.equipment_name == "合成设备-示教机械臂-A"
    assert prop.confirm_required is True
    assert prop.rule_source == "synthetic"
    d = prop.as_dict()
    assert d["start"] == "10:00" and d["end"] == "11:00"
    assert d["operation_id"].startswith("OP-BK-")
    # 关键：提案阶段库里必须有 0 条预约
    rows = env["svc"].list_bookings(ctx, SYN_BUS["class_1"])
    assert rows == []
    # 预览文本必须显式提示"确认前不写库"
    assert "确认前" in prop.preview_text()


def test_proposal_ordinal_out_of_range_fails(env):
    ctx = env["ctx"]["student_a"]()
    q = env["coord"].query_availability(ctx, EQ1, DATE)
    with pytest.raises(ContractError) as ei:
        env["coord"].build_proposal(ctx, equipment_id=EQ1, date=DATE,
                                    options=q["options"], ordinal=5)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_proposal_without_options_fails(env):
    with pytest.raises(ContractError) as ei:
        env["coord"].build_proposal(env["ctx"]["student_a"](), equipment_id=EQ1,
                                    date=DATE, options=[], ordinal=1)
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


# ---------------------------------------------------------------------------
# 4) 确认 -> 落库 + 审计
# ---------------------------------------------------------------------------
def test_confirm_commits_booking_with_audit(env):
    ctx = env["ctx"]["student_a"]()
    q = env["coord"].query_availability(ctx, EQ1, DATE)
    prop = env["coord"].build_proposal(ctx, equipment_id=EQ1, date=DATE,
                                       options=q["options"], ordinal=2,
                                       purpose="工业机器人实训", task_version_id="TV-SYN-001")
    res = env["coord"].confirm(ctx, prop, "confirm")
    assert res["committed"] is True
    assert res["status"] == "pending"
    assert res["booking_id"].startswith("BK-")
    # 库里真实存在，且镜像字段落库
    detail = env["svc"].booking_detail(ctx, res["booking_id"])
    assert detail["time_slot"] == DATE + "T10:00"
    assert detail["task_version_id"] == "TV-SYN-001"
    assert detail["status"] == "pending"
    # 审计链可回查（教师视角）
    audits = env["svc"].list_audits(env["ctx"]["teacher_c1"](), res["booking_id"])
    assert len(audits) == 1
    assert audits[0]["action"] == "CREATE_BOOKING_PENDING"
    assert len(audits[0]["actor_hash"]) == 12  # 哈希，非明文


def test_confirm_cancel_writes_nothing(env):
    ctx = env["ctx"]["student_a"]()
    q = env["coord"].query_availability(ctx, EQ1, DATE)
    prop = env["coord"].build_proposal(ctx, equipment_id=EQ1, date=DATE,
                                       options=q["options"], ordinal=1)
    res = env["coord"].confirm(ctx, prop, "cancel")
    assert res["committed"] is False
    assert res["reason"] == "user_cancelled"
    assert env["svc"].list_bookings(ctx, SYN_BUS["class_1"]) == []


# ---------------------------------------------------------------------------
# 5) 服务端重新校验：不信任提案
# ---------------------------------------------------------------------------
def test_second_confirm_same_slot_rejected_by_server(env):
    ctx = env["ctx"]["student_a"]()
    q = env["coord"].query_availability(ctx, EQ1, DATE)
    p1 = env["coord"].build_proposal(ctx, equipment_id=EQ1, date=DATE,
                                     options=q["options"], ordinal=1)
    assert env["coord"].confirm(ctx, p1, "confirm")["committed"] is True
    # 第二个提案（同一时段，不同 operation_id）—— 服务端必须拒绝
    p2 = env["coord"].build_proposal(ctx, equipment_id=EQ1, date=DATE,
                                     options=q["options"], ordinal=1)
    with pytest.raises(ContractError) as ei:
        env["coord"].confirm(ctx, p2, "confirm")
    assert ei.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_confirm_is_idempotent_on_same_operation_id(env):
    ctx = env["ctx"]["student_a"]()
    q = env["coord"].query_availability(ctx, EQ1, DATE)
    prop = env["coord"].build_proposal(ctx, equipment_id=EQ1, date=DATE,
                                       options=q["options"], ordinal=1)
    r1 = env["coord"].confirm(ctx, prop, "confirm")
    r2 = env["coord"].confirm(ctx, prop, "confirm")  # 同一 operation_id 重放
    assert r1["booking_id"] == r2["booking_id"]
    assert r2["idempotent"] is True
    assert len(env["svc"].list_bookings(ctx, SYN_BUS["class_1"])) == 1


def test_cross_class_confirm_blocked(env):
    """A 班学生查到自己班设备，但用自己的越权 ctx 提交 -> FAIL_AUTHZ。"""
    ctx_ok = env["ctx"]["student_a"]()
    q = env["coord"].query_availability(ctx_ok, EQ1, DATE)
    prop = env["coord"].build_proposal(ctx_ok, equipment_id=EQ1, date=DATE,
                                       options=q["options"], ordinal=1)
    with pytest.raises(ContractError) as ei:
        env["coord"].confirm(env["ctx"]["student_a_wrong_scope"](), prop, "confirm")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 6) 规则策略：真实校规未取得时必须回落合成规则
# ---------------------------------------------------------------------------
def test_rule_policy_defaults_to_synthetic(env):
    p = SchoolRulePolicy()
    assert p.source() == "synthetic"
    assert p.active_rules() == [r.as_dict() for r in SYNTHETIC_RULES]


def test_rule_policy_can_load_school_rules(env):
    p = SchoolRulePolicy()
    p.load([BookingRule("S1", "教研组长二次审批", "school")])
    assert p.source() == "school"
    assert p.active_rules()[0]["rule_source"] == "school"


def test_broken_equipment_blocks_query(env):
    """设备报修后，查询可用时段应全部不可用（真实业务状态联动）。"""
    ctx = env["ctx"]["student_a"]()
    env["svc"].report_repair(ctx, {"equipment_id": EQ1, "description": "合成检修"})
    out = env["coord"].query_availability(ctx, EQ1, DATE)
    assert out["available_count"] == 0
    assert all("in_repair" in u["reason"] for u in out["unavailable"])
