"""RAG-RETRIEVAL-ROUTING-06 / task-14 —— 知识问题意图路由回归测试。

覆盖：
  1) Lead 实测的 9 条样本：3 条知识样本必须进 ASK_STEP_KNOWLEDGE，
     5 条写入/其它样本分类不变，异常上报归 REQUEST_DIFFICULTY；
  2) 写意图优先：写词 + 知识句式并存时不得被误路由成知识查询；
  3) 可解释/可审计：classify_explained() 返回命中理由，且 Intent 枚举
     仍只有冻结的 5 个值（不新增）；
  4) 无评测题面别名 / 无答案文本 / 无 doc_id / chunk_id 硬编码；
  5) forced 覆盖、空输入、纯陈述句仍 UNKNOWN。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.agent.intent_rules import (DeterministicRouter, _explain_classify,
                             _KNOWLEDGE_QUESTION_PATTERNS, _DOMAIN_TERMS,
                             _WRITE_INTENT_MARKERS)
from src.contracts import Intent

KNOWLEDGE_SAMPLES = [
    "示教器是什么",
    "9V 电源点亮 LED 压降按多少算",
    "二极管为啥只能一个方向通电",
    # 既有已能识别的知识样本（零回归）
    "整流滤波稳压如何理解",
    "机器人报警 10036 怎么处理",
    "第二步如何理解",
    "第二步怎么理解",
]

WRITE_AND_OTHER_SAMPLES = [
    ("我今天训练遇到困难帮我记录", Intent.REQUEST_DIFFICULTY),
    ("设备异响要上报异常", Intent.REQUEST_DIFFICULTY),
    ("今天要做什么", Intent.ASK_TODAY_TASK),
    ("我的进度如何", Intent.ASK_PROGRESS),
]


@pytest.fixture()
def router():
    return DeterministicRouter()


# --------------------------------------------------------------------------- #
# 1) 9 条样本（Lead 实测事实）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", KNOWLEDGE_SAMPLES)
def test_knowledge_questions_route_to_ask_step_knowledge(router, text):
    assert router.classify(text) is Intent.ASK_STEP_KNOWLEDGE, (
        "知识问题必须进 ASK_STEP_KNOWLEDGE: %r" % text)
    intent, reasons = router.classify_explained(text)
    assert intent is Intent.ASK_STEP_KNOWLEDGE
    assert reasons and any("question/explanation pattern" in r for r in reasons), (
        "必须留下可审计的疑问句命中理由: %r" % text)


@pytest.mark.parametrize("text,expected", WRITE_AND_OTHER_SAMPLES)
def test_write_and_other_samples_keep_their_intent(router, text, expected):
    assert router.classify(text) is expected, (
        "%r 应路由为 %s，不得被知识句式抢走" % (text, expected.value))


def test_write_intent_marker_takes_precedence_over_knowledge_pattern(router):
    # 写词 + 疑问句式：写意图优先，绝不能变成知识查询
    for text in ("这个示教器怎么理解，帮我记录一下困难",
                 "进度如何理解，今天要做什么",
                 "设备异常怎么上报"):
        intent, reasons = router.classify_explained(text)
        assert intent is not Intent.ASK_STEP_KNOWLEDGE, (
            "写意图不得被误路由成知识查询: %r" % text)
        assert any("write-intent marker" in r for r in reasons)


# --------------------------------------------------------------------------- #
# 2) 可解释 / 可审计 / 冻结契约
# --------------------------------------------------------------------------- #
def test_intent_enum_is_still_the_frozen_five():
    assert {i.value for i in Intent} == {
        "ASK_TODAY_TASK", "ASK_STEP_KNOWLEDGE", "ASK_PROGRESS",
        "REQUEST_DIFFICULTY", "UNKNOWN",
    }


def test_explain_classify_is_a_pure_auditable_function():
    intent, reasons = _explain_classify("二极管为什么只能一个方向通电")
    assert intent is Intent.ASK_STEP_KNOWLEDGE
    assert isinstance(reasons, list) and reasons
    assert any("domain term" in r for r in reasons)
    # 重复调用结果稳定（纯函数、无隐藏状态）
    assert _explain_classify("二极管为什么只能一个方向通电") == (intent, reasons)


def test_forced_override_and_empty_input(router):
    assert DeterministicRouter(forced="UNKNOWN").classify("示教器是什么") is Intent.UNKNOWN
    assert router.classify("") is Intent.UNKNOWN
    assert router.classify(None) is Intent.UNKNOWN
    # 纯陈述句（无疑问句式、无求解释语义）仍 UNKNOWN
    assert router.classify("实训室里有一台示教器") is Intent.UNKNOWN


# --------------------------------------------------------------------------- #
# 3) 清理硬编码评测泄漏：常量不含题面口语别名 / 答案 / id
# --------------------------------------------------------------------------- #
def test_no_evaluation_question_aliases_or_answer_text_in_constants():
    banned = (
        "串进去的那个电阻", "电阻要承担什么", "两阶段", "粗排完再上精排",
        "德国那家机器人厂", "三个字母缩写", "一个方向通电",
        "eval_", "Q10", "Q09", "Q23", "doc_", "chunk_", "REAL-",
        "expected_evidence", "golden",
    )
    for name, seq in (("_KNOWLEDGE_QUESTION_PATTERNS", _KNOWLEDGE_QUESTION_PATTERNS),
                      ("_DOMAIN_TERMS", _DOMAIN_TERMS),
                      ("_WRITE_INTENT_MARKERS", tuple(m for m, _ in _WRITE_INTENT_MARKERS))):
        joined = "|".join(str(x) for x in seq)
        for b in banned:
            assert b not in joined, "%s 不得包含评测题面别名/答案/id: %r" % (name, b)


def test_domain_terms_are_real_subject_terms_only():
    # 领域词典只保留客观学科术语/型号类别，全部为通用词汇
    for term in _DOMAIN_TERMS:
        assert len(term) <= 12, "领域词典不应出现长口语短语: %r" % term

def test_question_audit_reports_each_matching_rule_once():
    intent, reasons = _explain_classify("夹爪为什么需要标定")
    assert intent is Intent.ASK_STEP_KNOWLEDGE
    question = next(r for r in reasons if r.startswith("question/explanation pattern: "))
    terms = next(r for r in reasons if r.startswith("domain term: "))
    assert question.split(": ", 1)[1].split(",") == ["为什么", "什么"]
    assert terms.split(": ", 1)[1].split(",") == ["夹爪", "标定"]


def test_equal_length_terms_follow_dictionary_order():
    intent, reasons = _explain_classify("碰撞检测 轨迹规划")
    assert intent is Intent.ASK_STEP_KNOWLEDGE
    assert reasons == ["noun-phrase query: 2 domain terms (轨迹规划,碰撞检测)"]
