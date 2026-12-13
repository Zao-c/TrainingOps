# -*- coding: utf-8 -*-
"""T1-C：结构化赛规巡检与错题归因 —— 单元测试。

设计原则
--------
1. 全离线：不联网、不调 LLM、不读外部数据库，只吃 assets/competition/scoring_rubric.json。
2. 真断言：不仅断言"有字段"，而是逐项核对 状态 / 分数 / 扣分与总分闭合关系。
3. 覆盖任务要求的三个场景：满分合规、多扣分点、缺证据不给分；
   另补授权与身份两条红线用例（跨班 FAIL_AUTHZ、身份字段泄漏 FAIL_SCHEMA）。
"""
import copy
import json
import os

import pytest

from src.contracts import ContractError, FailCode, TrustedContext
from src.teaching.competition_inspector import (
    DEFAULT_RUBRIC_PATH,
    MISSING,
    STATUS_DEDUCT,
    STATUS_MISSING,
    STATUS_PASS,
    CompetitionInspector,
    _walk,
    clear_rubric_cache,
    load_rubric,
)

TENANT = "TEN-SYN"
CLASS_C = "C1-SYN"
CLASS_OTHER = "C2-SYN"


def ctx(classes=(CLASS_C,), user="STU-SYN-A", role="student"):
    return TrustedContext.from_session(user, role, TENANT, list(classes),
                                       "TRC-T1C", "REQ-T1C")


def _item_map(report):
    return {item["item_id"]: item for module in report["modules"] for item in module["items"]}


def _full_submission(**overrides):
    """一份"全部合规"的提交：每项都能取到证据且判定通过。"""
    data = {
        "grade_id": "GRADE-SYN-001",
        "class_id": CLASS_C,
        "task_version_id": "TV-SYN-PALLET-1",
        "checklist": {
            "safety_guard_confirmed": True,
            "singularity_checked": True,
            "final_signoff": True,
        },
        "params": {
            "power_on_sequence": ["主控", "伺服", "气源"],
            "teach_points": ["P1", "P2", "P3", "P4", "P5", "P6"],
            "speed_ratio": 10,
        },
        "operation_log": [
            {"event_type": "tool_frame_calibrated", "at": "2026-12-09T09:01:00"},
            {"event_type": "dry_run", "at": "2026-12-09T09:20:00"},
            {"event_type": "fault_cleared", "at": "2026-12-09T09:35:00", "code": "SRVO-050"},
        ],
    }
    data.update(overrides)
    return data


@pytest.fixture()
def inspector():
    return CompetitionInspector()


# ---------------------------------------------------------------------------
# 0. 细则文件本身
# ---------------------------------------------------------------------------
def test_rubric_is_external_and_self_consistent():
    """细则必须是外置 JSON，且逐项分数之和等于满分（防止人工改表改错）。"""
    rubric = load_rubric()
    assert rubric["synthetic"] is True
    assert "不冒充" in rubric["synthetic_notice"]
    assert os.path.abspath(DEFAULT_RUBRIC_PATH).endswith(
        os.path.join("assets", "competition", "scoring_rubric.json"))
    items = [item for module in rubric["modules"] for item in module["items"]]
    assert sum(item["full_score"] for item in items) == rubric["full_score"]
    # 每项都必须带齐：检查项 ID / 满分 / 扣分触发条件 / 常见错因 / 手册出处。
    for item in items:
        assert item["item_id"]
        assert item["full_score"] > 0
        assert item["deduct"]["trigger"]
        assert item["common_causes"]
        assert item["reference"]["manual"] and item["reference"]["knowledge_point"]


def test_engine_has_no_hardcoded_deduction_points():
    """引擎里不能出现具体赛规规则：换一份细则，判定必须跟着变。

    这条是"策略与执行解耦"的可执行版本——防的是"改细则必须改 Python"这一退路。
    """
    source_path = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))), "src", "teaching",
        "competition_inspector.py")
    with open(source_path, "r", encoding="utf-8") as handle:
        source = handle.read()
    rubric = load_rubric()
    for module in rubric["modules"]:
        for item in module["items"]:
            assert item["item_id"] not in source, item["item_id"]
            assert item["deduct"]["trigger"] not in source


# ---------------------------------------------------------------------------
# 1. 满分合规样本 → 全 PASS，实得 == 满分，无扣分项
# ---------------------------------------------------------------------------
def test_compliant_submission_scores_full_marks(inspector):
    report = inspector.inspect(ctx(), _full_submission())
    items = _item_map(report)
    assert len(items) == 9
    assert all(item["status"] == STATUS_PASS for item in items.values()), \
        {k: v["status"] for k, v in items.items()}

    scoring = report["scoring"]
    assert scoring["full_score"] == 100
    assert scoring["earned_score"] == 100
    assert scoring["earned_score"] == scoring["full_score"]
    assert scoring["deducted_score"] == 0
    assert scoring["missing_score"] == 0
    assert scoring["deduct_count"] == 0
    assert scoring["missing_count"] == 0
    assert scoring["score_ratio"] == 1.0
    assert scoring["grade"] == "优秀"

    # 无扣分项、无归因、无待改进建议。
    assert report["deductions"] == []
    assert report["attribution"] == []
    assert report["next_actions"] == []
    assert report["llm_used"] is False


def test_module_subtotals_add_up_to_full_marks(inspector):
    report = inspector.inspect(ctx(), _full_submission())
    assert [m["earned_score"] for m in report["modules"]] == [30, 40, 30]
    assert sum(m["earned_score"] for m in report["modules"]) == report["scoring"]["earned_score"]


# ---------------------------------------------------------------------------
# 2. 多扣分点样本 → 正确 DEDUCT，扣分明细与总分对得上
# ---------------------------------------------------------------------------
def test_multiple_deductions_match_score_breakdown(inspector):
    """三处明确违规：上电顺序错(10) + 示教点不足(15) + 速度超限(10)。"""
    submission = _full_submission(
        params={
            "power_on_sequence": ["气源", "主控", "伺服"],   # M1-02 违规 -> 扣 10
            "teach_points": ["P1", "P2"],                   # M2-01 不足 -> 扣 15
            "speed_ratio": 100,                             # M2-02 超限 -> 扣 10
        },
    )
    report = inspector.inspect(ctx(), submission)
    items = _item_map(report)

    for item_id in ("M1-02", "M2-01", "M2-02"):
        assert items[item_id]["status"] == STATUS_DEDUCT, item_id
        assert items[item_id]["awarded_score"] == 0
    # 其余项不受牵连，仍为 PASS。
    others = [i for k, i in items.items() if k not in ("M1-02", "M2-01", "M2-02")]
    assert all(item["status"] == STATUS_PASS for item in others)

    scoring = report["scoring"]
    assert scoring["deduct_count"] == 3
    assert scoring["deducted_score"] == 35
    assert scoring["earned_score"] == 65
    # 分数闭合：实得 + 扣分 + 缺证据 == 满分。
    assert (scoring["earned_score"] + scoring["deducted_score"]
            + scoring["missing_score"]) == scoring["full_score"]

    # 扣分明细与总分逐条对得上（不是只断言总数）。
    detail = {d["item_id"]: d for d in report["deductions"]}
    assert sorted(detail) == ["M1-02", "M2-01", "M2-02"]
    assert detail["M1-02"]["deducted_score"] == 10
    assert detail["M2-01"]["deducted_score"] == 15
    assert detail["M2-02"]["deducted_score"] == 10
    assert sum(d["deducted_score"] for d in detail.values()) == scoring["deducted_score"]

    # 模块小计：M1 只剩两项(20)，M2 只剩奇异点自检(15)，M3 全对(30)。
    modules = {m["module_id"]: m for m in report["modules"]}
    assert modules["M1"]["earned_score"] == 20
    assert modules["M2"]["earned_score"] == 15
    assert modules["M3"]["earned_score"] == 30


def test_deduction_carries_attribution_and_reference(inspector):
    """错题归因必须落到具体检查项 ID + 手册/知识点出处 + 改进建议。"""
    submission = _full_submission(params={
        "power_on_sequence": ["气源", "主控", "伺服"],
        "teach_points": ["P1", "P2", "P3", "P4", "P5", "P6"],
        "speed_ratio": 10,
    })
    report = inspector.inspect(ctx(), submission)
    entry = [d for d in report["attribution"] if d["item_id"] == "M1-02"]
    assert len(entry) == 1
    entry = entry[0]
    assert entry["status"] == STATUS_DEDUCT
    assert entry["score_impact"] == 10
    assert entry["reference"]["manual"]
    assert entry["reference"]["knowledge_point"].startswith("KP-")
    assert entry["reference"]["page"]
    assert entry["common_causes"], "扣分项必须给出常见错因，否则归因只是分数差"
    assert entry["reason"]

    actions = [a for a in report["next_actions"] if a["item_id"] == "M1-02"]
    assert len(actions) == 1
    assert actions[0]["priority"] == 1
    assert actions[0]["score_at_stake"] == 10
    assert actions[0]["action"]
    assert actions[0]["reference"]["knowledge_point"].startswith("KP-")


# ---------------------------------------------------------------------------
# 3. 缺证据样本 → MISSING_EVIDENCE 且该分未计入
# ---------------------------------------------------------------------------
def test_missing_evidence_is_not_scored(inspector):
    """整份自检清单缺失：三个 is_true 项既不得分也不算扣分。

    这是本任务最关键的一条：如果缺证据被判 PASS，交空表就能拿满分；
    如果被判 DEDUCT，就把"没交材料"误记成"做错了"。两种都不允许。
    """
    submission = _full_submission()
    submission.pop("checklist")
    report = inspector.inspect(ctx(), submission)
    items = _item_map(report)

    for item_id in ("M1-01", "M2-03", "M3-03"):
        item = items[item_id]
        assert item["status"] == STATUS_MISSING, item_id
        assert item["awarded_score"] == 0, "缺证据不得计入得分"
        assert item["deducted_score"] == 0, "缺证据不等于答错，不得计入扣分"
        assert item["unscored_score"] == item["full_score"]
        assert item["reason"].startswith("缺少 checklist")

    scoring = report["scoring"]
    assert scoring["missing_count"] == 3
    # M1-01(10) + M2-03(15) + M3-03(10) = 35，三项分额不同，不能手滑当成 30。
    assert scoring["missing_score"] == 35
    assert scoring["earned_score"] == 65, "35 分缺证据必须从实得里扣掉"
    assert scoring["obtainable_score"] == 65
    assert scoring["earned_score"] < scoring["full_score"], "缺证据绝不能拿满分"
    assert scoring["deducted_score"] == 0
    assert (scoring["earned_score"] + scoring["deducted_score"]
            + scoring["missing_score"]) == scoring["full_score"]
    # 以满分分母定档：缺证据视为未完成。
    assert scoring["score_ratio"] == 0.65


def test_missing_evidence_is_not_reported_as_compliant(inspector):
    """缺证据的项不得出现在 PASS 里，也不得被误报成 DEDUCT。"""
    submission = _full_submission()
    submission.pop("operation_log")
    report = inspector.inspect(ctx(), submission)
    items = _item_map(report)
    for item_id in ("M1-03", "M3-01", "M3-02"):
        assert items[item_id]["status"] == STATUS_MISSING
        assert items[item_id]["status"] != STATUS_PASS
        assert items[item_id]["status"] != STATUS_DEDUCT
    assert report["scoring"]["deducted_score"] == 0
    assert report["scoring"]["earned_score"] == 70


def test_empty_log_is_missing_evidence_not_pass(inspector):
    """交了空日志数组 == 没交证据（堵住"空表满分"漏洞）。"""
    submission = _full_submission(operation_log=[])
    report = inspector.inspect(ctx(), submission)
    items = _item_map(report)
    assert items["M1-03"]["status"] == STATUS_MISSING
    assert items["M3-01"]["status"] == STATUS_MISSING
    assert report["scoring"]["earned_score"] == 70


def test_explicit_null_confidence_is_missing_evidence(inspector):
    """显式提交 null（"我确认不了"）判缺证据，而不是判错。"""
    submission = _full_submission(checklist={
        "safety_guard_confirmed": None,
        "singularity_checked": True,
        "final_signoff": True,
    })
    report = inspector.inspect(ctx(), submission)
    items = _item_map(report)
    assert items["M1-01"]["status"] == STATUS_MISSING
    assert items["M2-03"]["status"] == STATUS_PASS


def test_failed_check_is_deduction_not_missing(inspector):
    """交了证据但明确为否：是 DEDUCT，不是 MISSING——两者必须可区分。"""
    submission = _full_submission(checklist={
        "safety_guard_confirmed": False,
        "singularity_checked": True,
        "final_signoff": True,
    })
    report = inspector.inspect(ctx(), submission)
    items = _item_map(report)
    assert items["M1-01"]["status"] == STATUS_DEDUCT
    assert items["M1-01"]["deducted_score"] == 10
    assert items["M1-01"]["unscored_score"] == 0
    assert report["scoring"]["missing_score"] == 0
    assert report["scoring"]["deducted_score"] == 10


# ---------------------------------------------------------------------------
# 4. 授权与身份红线
# ---------------------------------------------------------------------------
def test_cross_class_is_fail_authz(inspector):
    """跨班必须硬拒绝，不得静默过滤成空报告。"""
    submission = _full_submission(class_id=CLASS_OTHER)
    with pytest.raises(ContractError) as ei:
        inspector.inspect(ctx(classes=(CLASS_C,)), submission)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_identity_field_in_body_is_rejected(inspector):
    submission = _full_submission()
    submission["user_id"] = "STU-OTHER"
    with pytest.raises(ContractError) as ei:
        inspector.inspect(ctx(), submission)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    assert "user_id" in ei.value.detail["leaked_identity_fields"]


def test_identity_field_nested_in_params_is_rejected(inspector):
    """身份字段藏在 params 里同样拒绝：params 是任意参数表，最容易藏东西。"""
    submission = _full_submission(params={
        "power_on_sequence": ["主控", "伺服", "气源"],
        "teach_points": ["P1", "P2", "P3", "P4", "P5", "P6"],
        "speed_ratio": 10,
        "role": "teacher",
    })
    with pytest.raises(ContractError) as ei:
        inspector.inspect(ctx(), submission)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    assert "role" in ei.value.detail["leaked_identity_fields"]


def test_unknown_field_is_rejected_not_silently_ignored(inspector):
    """拼错字段名要报错：静默忽略会让报告退化成"全项缺证据"，掩盖真实原因。"""
    submission = _full_submission()
    submission["param"] = {"speed_ratio": 10}
    with pytest.raises(ContractError) as ei:
        inspector.inspect(ctx(), submission)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    assert "param" in ei.value.detail["unknown"]


def test_missing_grade_or_class_id_is_schema_error(inspector):
    for drop in ("grade_id", "class_id"):
        submission = _full_submission()
        submission.pop(drop)
        with pytest.raises(ContractError) as ei:
            inspector.inspect(ctx(), submission)
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA


# ---------------------------------------------------------------------------
# 5. HTTP 层
# ---------------------------------------------------------------------------
def _handlers():
    from src.api.competition_routes import CompetitionHandlers
    return CompetitionHandlers(None)


def test_http_inspect_returns_report():
    handlers = _handlers()
    status, payload = handlers.dispatch("POST", "/api/competition/inspect", {},
                                        ctx(), _full_submission())
    assert status == 200
    assert payload["ok"] is True
    assert payload["scoring"]["earned_score"] == 100


def test_http_returns_none_for_other_routes():
    """返回 None = 不归我管，交回 app.dispatch 继续匹配。"""
    handlers = _handlers()
    assert handlers.dispatch("GET", "/api/practice/list", {}, ctx(), {}) is None
    assert handlers.dispatch("POST", "/api/competition/other", {}, ctx(), {}) is None
    assert handlers.dispatch("POST", "/api/student/tasks", {}, ctx(), {}) is None


def test_http_rejects_identity_field_before_scoring():
    handlers = _handlers()
    submission = _full_submission()
    submission["trace_id"] = "TRC-FAKE"
    with pytest.raises(ContractError) as ei:
        handlers.dispatch("POST", "/api/competition/inspect", {}, ctx(), submission)
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_http_propagates_cross_class_authz_error():
    """ContractError 原样抛出，由 app._err 统一映射，handler 不自己拼错误响应。"""
    handlers = _handlers()
    with pytest.raises(ContractError) as ei:
        handlers.dispatch("POST", "/api/competition/inspect", {},
                          ctx(classes=(CLASS_C,)), _full_submission(class_id=CLASS_OTHER))
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 6. 辅助函数与细则校验
# ---------------------------------------------------------------------------
def test_walk_returns_missing_sentinel_not_none():
    assert _walk({"a": {"b": 1}}, "a.b") == 1
    assert _walk({"a": {}}, "a.b") is MISSING
    assert _walk({}, "a") is MISSING
    assert _walk({"a": None}, "a") is MISSING, "显式 None 视为缺证据"
    assert _walk([1, 2], "") == [1, 2], "空 path 表示整份证据"
    assert MISSING is not None


def test_rubric_full_score_mismatch_is_rejected(tmp_path):
    """细则总分与逐项之和不一致必须报错：否则报告数字"看着正常"却算错。"""
    rubric = copy.deepcopy(load_rubric())
    rubric["full_score"] = 99
    path = tmp_path / "bad_rubric.json"
    path.write_text(json.dumps(rubric, ensure_ascii=False), encoding="utf-8")
    clear_rubric_cache()
    try:
        with pytest.raises(ContractError) as ei:
            CompetitionInspector(rubric_path=str(path))
        assert ei.value.fail_code is FailCode.FAIL_DB
    finally:
        clear_rubric_cache()


def test_rubric_unknown_check_kind_is_rejected(tmp_path):
    """细则引用未知检查原语必须报错，不能静默判 PASS 或 DEDUCT。"""
    rubric = copy.deepcopy(load_rubric())
    rubric["modules"][0]["items"][0]["check"] = {"kind": "vibes"}
    path = tmp_path / "bad_kind.json"
    path.write_text(json.dumps(rubric, ensure_ascii=False), encoding="utf-8")
    clear_rubric_cache()
    try:
        with pytest.raises(ContractError) as ei:
            CompetitionInspector(rubric_path=str(path))
        assert ei.value.fail_code is FailCode.FAIL_DB
        assert "vibes" in ei.value.message
    finally:
        clear_rubric_cache()


def test_rubric_change_alone_changes_scoring(tmp_path):
    """换细则不改代码：把 M2-02 的速度上限放宽到 100，同一份提交由 DEDUCT 变 PASS。

    这条直接证明"策略与执行解耦"不是口号：脚本里没有 30 这个硬编码阈值。
    """
    rubric = copy.deepcopy(load_rubric())
    for module in rubric["modules"]:
        for item in module["items"]:
            if item["item_id"] == "M2-02":
                item["check"]["max"] = 100
    path = tmp_path / "relaxed.json"
    path.write_text(json.dumps(rubric, ensure_ascii=False), encoding="utf-8")
    clear_rubric_cache()
    try:
        relaxed = CompetitionInspector(rubric_path=str(path))
        submission = _full_submission(params={
            "power_on_sequence": ["主控", "伺服", "气源"],
            "teach_points": ["P1", "P2", "P3", "P4", "P5", "P6"],
            "speed_ratio": 100,
        })
        report = relaxed.inspect(ctx(), submission)
        assert _item_map(report)["M2-02"]["status"] == STATUS_PASS
        assert report["scoring"]["earned_score"] == 100
    finally:
        clear_rubric_cache()
    # 原细则下同一份提交必须是 DEDUCT，确保上面的结论不是巧合。
    strict = CompetitionInspector()
    report = strict.inspect(ctx(), submission)
    assert _item_map(report)["M2-02"]["status"] == STATUS_DEDUCT

