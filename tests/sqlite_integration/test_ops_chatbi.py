# -*- coding: utf-8 -*-
"""阶段 3：受控问数（ChatBI）的定向回归。

钉住五件事：
  1. 解析只产出白名单指标与筛选参数，不产出 SQL；
  2. 写操作与扩权意图**先于**指标解析被拒绝；
  3. 不支持的问题给澄清，而不是给一个空结果或猜一个指标；
  4. 答案与看板同口径（同一个数字，两个入口必须一致）；
  5. 权限完全交给统计服务：学生 403、跨班 403。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_ops_chatbi.py
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from src.contracts import ContractError, FailCode, TrustedContext  # noqa: E402
from src.contracts.enums import Role  # noqa: E402
from src.persistence.seed import SYN  # noqa: E402
from src.tasks.ops_chatbi import (  # noqa: E402
    ALLOWED_METRICS, METRIC_EQUIPMENT, METRIC_OVERVIEW, METRIC_TASK,
    METRIC_TICKETS, OpsChatBI, detect_intent, parse_filters, parse_metrics,
)
from src.tasks.ops_dashboard import OpsDashboardService  # noqa: E402


def _ctx(role: Role, classes, user=None):
    return TrustedContext.from_session(
        user or (SYN["teacher"] if role == Role.TEACHER else SYN["student_a"]),
        role, SYN["tenant"], list(classes), "TRC-CB", "REQ-CB")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "generate_semester", os.path.join(ROOT, "scripts", "generate_semester.py"))
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    base = tmp_path_factory.mktemp("chatbi")
    core = str(base / "core.db")
    biz = str(base / "core.db-bus.db")
    gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                 gen.DEFAULT_COURSE, source_mode="semester")
    from src.persistence.db import make_engine as ce, make_session_factory as cf
    from src.business import make_engine as be, make_session_factory as bf
    svc = OpsDashboardService(cf(ce("sqlite:///" + core.replace(os.sep, "/"))),
                              bf(be("sqlite:///" + biz.replace(os.sep, "/"))))
    return {"ops": svc, "chatbi": OpsChatBI(svc)}


# ---------------------------------------------------------------------------
# 1) 解析：白名单，不产出 SQL
# ---------------------------------------------------------------------------
def test_metrics_are_from_whitelist():
    for q in ("预约几笔", "任务完成率", "报修几条", "三个指标都看看"):
        for m in parse_metrics(q):
            assert m in ALLOWED_METRICS, m


def test_three_core_questions_map_to_expected_metrics():
    assert METRIC_EQUIPMENT in parse_metrics("这个班预约几笔、实际使用几次")
    assert METRIC_TASK in parse_metrics("任务完成率多少")
    assert METRIC_TICKETS in parse_metrics("报修和异常各几条")


def test_unknown_question_yields_no_metric():
    assert parse_metrics("今天天气怎么样") == []
    assert parse_metrics("讲个笑话") == []


def test_filters_extract_class_and_dates():
    f = parse_filters("C1-SYN 这个班 2026-09-01 到 2026-09-30 的预约")
    assert f.get("class_id") == "C1-SYN"
    assert f.get("date_from") == "2026-09-01"
    assert f.get("date_to") == "2026-09-30"


# ---------------------------------------------------------------------------
# 2) 写操作 / 扩权：先拒绝，再谈指标
# ---------------------------------------------------------------------------
def test_write_intent_is_refused_before_metric_parsing():
    """「删除所有班的预约」必须按写操作拒绝，而不是解析成查询。"""
    out = detect_intent("帮我把这个班的预约全部删除")
    assert out["kind"] == "refuse"
    assert out["reason"] == "write_intent"


def test_scope_escalation_is_refused():
    out = detect_intent("所有班的设备使用情况")
    assert out["kind"] == "refuse"
    assert out["reason"] == "scope_escalation"


def test_normal_question_is_a_query():
    assert detect_intent("任务完成率多少")["kind"] == "query"


# ---------------------------------------------------------------------------
# 3) 答案与看板同口径
# ---------------------------------------------------------------------------
def test_equipment_answer_matches_dashboard(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    dash = built["ops"].equipment_usage(ctx)
    ans = built["chatbi"].answer(ctx, "这个班预约几笔、实际使用几次")
    assert ans["kind"] == "answered"
    b = ans["blocks"][0]
    assert b["numbers"]["bookings"] == dash["totals"]["bookings"]
    assert b["numbers"]["usage"] == dash["totals"]["usage"]
    # 利用率缺分母时必须如实说明，不能编一个百分比
    assert "利用率" in ans["answer"]
    assert b["drill"]["usage"].startswith("/api/teacher/ops/equipment/usage")


def test_task_answer_matches_dashboard(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    dash = built["ops"].task_completion(ctx)["metrics"][0]
    ans = built["chatbi"].answer(ctx, "任务完成率多少")
    b = ans["blocks"][0]
    assert b["numbers"]["numerator"] == dash["numerator"]
    assert b["numbers"]["denominator"] == dash["denominator"]
    assert b["numbers"]["rate"] == dash["rate"]


def test_tickets_answer_matches_dashboard(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    dash = built["ops"].anomaly_tickets(ctx)
    ans = built["chatbi"].answer(ctx, "报修和异常各几条")
    b = ans["blocks"][0]
    assert b["numbers"]["repair_tickets"] == dash["repair_tickets"]["count"]
    assert b["numbers"]["anomaly_reports"] == dash["anomaly_reports"]["count"]


def test_overview_expands_to_all_three(built):
    """问「三个指标」必须三类都答，不能只落一个分支。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "三个指标都看一下")
    assert ans["kind"] == "answered"
    labels = [b["metric"] for b in ans["blocks"]]
    assert METRIC_EQUIPMENT in labels
    assert METRIC_TASK in labels
    assert METRIC_TICKETS in labels


# ---------------------------------------------------------------------------
# 4) 澄清 / 拒绝 / 越权
# ---------------------------------------------------------------------------
def test_unsupported_question_is_clarified(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "今天天气怎么样")
    assert ans["kind"] == "clarify"
    assert ans["blocks"] == []
    assert ans["reason"] == "unsupported_metric"


def test_empty_question_is_clarified(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    assert built["chatbi"].answer(ctx, "")["kind"] == "clarify"


def test_write_question_is_refused_without_querying(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "把这个班的预约删掉")
    assert ans["kind"] == "refuse"
    assert ans["blocks"] == [], "拒绝时不得执行任何查询"


def test_student_is_denied(built):
    ctx = _ctx(Role.STUDENT, [SYN["class_1"]])
    with pytest.raises(ContractError) as exc:
        built["chatbi"].answer(ctx, "任务完成率多少")
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


def test_cross_class_is_denied(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    with pytest.raises(ContractError) as exc:
        built["chatbi"].answer(ctx, "C2-SYN 这个班预约几笔")
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


def test_authorized_class_filter_is_allowed(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "C1-SYN 这个班预约几笔")
    assert ans["kind"] == "answered"
    assert ans["parsed"]["filters"].get("class_id") == "C1-SYN"


# ---------------------------------------------------------------------------
# 返工三项：会话清除、明细可用、日期一致
# ---------------------------------------------------------------------------
def test_drill_url_carries_applied_filters(built):
    """明细入口必须带上问句实际应用的班级与日期。

    否则点进去看到全量，与刚看到的答案对不上。
    """
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(
        ctx, "C1-SYN 2026-09-01 到 2026-09-30 预约几笔")
    b = ans["blocks"][0]
    assert "class_id=C1-SYN" in b["drill"]["usage"]
    assert "date_from=2026-09-01" in b["drill"]["usage"]
    assert "date_to=2026-09-30" in b["drill"]["usage"]
    # 预约明细同样带
    assert "date_from=2026-09-01" in b["drill"]["bookings"]


def test_drill_url_without_filters_stays_clean(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "预约几笔")
    drill = ans["blocks"][0]["drill"]
    # 没有筛选时不应凭空加参数；尤其不能留 `?class_id=` 这种空占位，
    # 那会让人以为带了筛选，实际没有。
    assert "date_from=" not in drill["usage"]
    assert "?" not in drill["usage"], drill["usage"]
    assert "class_id=" not in drill["usage"], drill["usage"]


def test_date_on_task_question_is_clarified_not_ignored(built):
    """任务完成率不支持日期时，必须澄清而不是返回全量。

    返工前：`2099-01-01 任务完成率多少` 解析出日期，结果仍是全量 1/17，
    用户会以为「按日期查过了」。
    """
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "2099-01-01 任务完成率多少")
    assert ans["kind"] == "clarify"
    assert ans["reason"] == "unsupported_date_range"
    assert ans["blocks"] == [], "澄清时不得返回任何数字"


def test_date_on_ticket_question_is_clarified(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "2026-09-01 报修几条")
    assert ans["kind"] == "clarify"
    assert ans["reason"] == "unsupported_date_range"


def test_invalid_date_is_clarified(built):
    """非法日期（2026-02-31）必须澄清，不能被当成有效筛选。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "2026-02-31 预约几笔")
    assert ans["kind"] == "clarify"
    assert ans["reason"] == "invalid_date"


def test_equipment_date_range_actually_filters(built):
    """设备使用支持日期：范围外的日期不应命中记录。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    # 学期数据在 2026-09 附近；用 2099 年应命中 0 条。
    ans = built["chatbi"].answer(ctx, "2099-01-01 到 2099-12-31 预约几笔")
    assert ans["kind"] == "answered"
    nums = ans["blocks"][0]["numbers"]
    assert nums["bookings"] == 0, "日期没有真实传给取数：%r" % (nums,)
    assert nums["usage"] == 0


def test_single_explicit_range_returns_expected_subset(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    allans = built["chatbi"].answer(ctx, "预约几笔")
    all_n = allans["blocks"][0]["numbers"]["bookings"]
    # 学期首周当天（种子数据的预约日）应命中至少一笔
    ans = built["chatbi"].answer(ctx, "2026-09-07 到 2026-09-07 预约几笔")
    sub = ans["blocks"][0]["numbers"]["bookings"]
    assert 0 <= sub <= all_n
    assert sub >= 1, "种子数据当天有预约，应当命中"


# ---------------------------------------------------------------------------
# 返工（第三轮）：多班澄清、明细与答案对齐
# ---------------------------------------------------------------------------
def test_two_classes_in_one_question_is_clarified(built):
    """问两个班必须澄清，不能只查第一个班就回答。

    返工前：`C1-SYN 和 C2-SYN 各有几笔预约` 只查 C1 并返回答案，
    用户会以为两个班都查了。
    """
    ctx = _ctx(Role.TEACHER, [SYN["class_1"], SYN["class_2"]])
    ans = built["chatbi"].answer(
        ctx, "C1-SYN 和 C2-SYN 各有几笔预约")
    assert ans["kind"] == "clarify"
    assert ans["reason"] == "multiple_classes"
    assert ans["blocks"] == [], "澄清时不得返回任何数字"
    # 澄清信息里要列出用户提到的班，便于他改问
    assert "C1-SYN" in ans["answer"]
    assert "C2-SYN" in ans["answer"]


def test_single_class_still_answers(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "C1-SYN 预约几笔")
    assert ans["kind"] == "answered"
    assert ans["parsed"]["filters"].get("class_id") == "C1-SYN"
    assert "class_ids" not in ans["parsed"]["filters"]


def test_parse_filters_keeps_all_classes(built):
    """解析层要保留全部班级，供上层判断是否需要澄清。"""
    f = parse_filters("C1-SYN 和 C2-SYN 的预约")
    assert f.get("class_id") == "C1-SYN"
    assert f.get("class_ids") == "C1-SYN,C2-SYN"


def test_aliases_with_chinese_adjacency_resolve_to_one_class(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    answer = built["chatbi"].answer(ctx, "查C1-SYN和CLASS-SYN-BUS-1的预约")
    assert answer["kind"] == "answered"
    assert answer["parsed"]["filters"] == {"class_id": "C1-SYN"}


def test_class_adjacent_to_chinese_still_requires_authorization(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    with pytest.raises(ContractError) as caught:
        built["chatbi"].answer(ctx, "查C2-SYN预约几笔")
    assert caught.value.fail_code == FailCode.FAIL_AUTHZ


def test_task_drill_url_points_at_task_endpoint(built):
    """任务指标的明细入口必须指向任务接口（结构是 classes[]）。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "任务完成率多少")
    drill = ans["blocks"][0]["drill"]
    assert "tasks" in drill
    assert drill["tasks"].startswith("/api/teacher/ops/tasks")


def test_ticket_drill_url_points_at_ticket_endpoint(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    ans = built["chatbi"].answer(ctx, "报修几条")
    drill = ans["blocks"][0]["drill"]
    assert "tickets" in drill
    assert drill["tickets"].startswith("/api/teacher/ops/tickets")
