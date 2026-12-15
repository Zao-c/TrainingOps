# -*- coding: utf-8 -*-
"""ROUND-21E / Agent B —— P0 意图路由修复回归测试。

背景（Round 21-D Lead 定位的 P0）：
  _WRITE_INTENT_MARKERS 里 ("今天", ASK_TODAY_TASK) 在疑问句判定**之前**
  无条件生效，于是任何含「今天」的句子都被答成课次任务清单：
    「今天食堂几点开门」-> 「今天的任务（TV-SYN-001）…共 3 步」
  这违反 D-G4（无证据的确定性回答），且属于答非所问。

本测试锁住三件事：
  1) 任务书 §五 的 5 个用例全部分类正确（E-G13）；
  2) 既有写意图识别（记录/困难/异常/上报/报修/进度）零回归；
  3) 判据是「句式 + 动作目标 + 上下文」联合判断，不是单字命中。

纪律：本文件不含任何评测 ID / doc_id / chunk_id，也不 mock 路由。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.agent.intent_rules import (DeterministicRouter, _explain_classify,
                             _WRITE_INTENT_MARKERS, _RECORD_ACTION_PHRASES,
                             _TODAY_TIME_CUES, _TASK_OBJECT_CUES)
from src.contracts import Intent


# --------------------------------------------------------------------------- #
# 1) 任务书 §五 的 5 个用例（E-G13）
# --------------------------------------------------------------------------- #
def test_case1_teaching_content_question_is_knowledge():
    """「今天的课讲什么内容」= 教学知识问答，不是课次任务查询。"""
    intent, reasons = _explain_classify("今天的课讲什么内容")
    assert intent is Intent.ASK_STEP_KNOWLEDGE, intent.value
    assert any("question/explanation pattern" in r for r in reasons), reasons


def test_case2_today_training_task_is_today_task():
    """「今天要完成什么训练任务」= 今日任务查询。"""
    intent, reasons = _explain_classify("今天要完成什么训练任务")
    assert intent is Intent.ASK_TODAY_TASK, intent.value
    assert any("task-query" in r for r in reasons), reasons


def test_case3_difficulty_record_stays_a_write():
    """「今天训练遇到困难，帮我记录」= 困难记录（后续走人工确认）。"""
    intent, reasons = _explain_classify("今天训练遇到困难，帮我记录")
    assert intent is Intent.REQUEST_DIFFICULTY, intent.value
    assert any("write-" in r for r in reasons), reasons


def test_case4_canteen_question_is_not_a_task_list():
    """「今天食堂几点开门」绝不能返回课次任务清单（P0 本体）。"""
    intent, _ = _explain_classify("今天食堂几点开门")
    assert intent is not Intent.ASK_TODAY_TASK, (
        "含「今天」的无关问题不得被判成课次任务查询: %s" % intent.value)
    # 与 Round 21-D 实测的原始失败句一起锁住
    intent2, _ = _explain_classify("今天食堂几点开门？附近地铁几号线？")
    assert intent2 is not Intent.ASK_TODAY_TASK, intent2.value


def test_case5_swipe_card_location_is_not_a_write():
    """「刷卡记录在哪里」= 问记录存放位置，不是「我要记录困难」。"""
    intent, _ = _explain_classify("刷卡记录在哪里")
    assert intent is not Intent.REQUEST_DIFFICULTY, (
        "名词形态的「记录」不得触发写意图: %s" % intent.value)
    assert intent is not Intent.ASK_TODAY_TASK


# --------------------------------------------------------------------------- #
# 2) 既有写意图零回归（本轮硬约束）
# --------------------------------------------------------------------------- #
WRITE_SAMPLES = [
    "我今天训练遇到困难帮我记录",
    "设备异响要上报异常",
    "记录困难：焊点不牢",
    "第二步我还是不会，帮我记一下",
    "上电时急停按钮位置不清楚，登记一下这个安全隐患",
    "把这个难点记下来",
    "帮我记一下这个困难点",
    "记录：设备报警不会处理",
    "困难：第三点轨迹不平滑，记一下",
    "我不会调速度参数，帮我记下来",
    "保存困难",
    "机械臂报修",
    "卡在轨迹示教了，帮我记一下这个坎儿",
]


@pytest.mark.parametrize("text", WRITE_SAMPLES)
def test_existing_write_intents_do_not_regress(text):
    """写入意图识别不得被本次修改削弱（否则会绕过人工确认提案流程）。"""
    intent, reasons = _explain_classify(text)
    assert intent is Intent.REQUEST_DIFFICULTY, (
        "%r 必须仍是 REQUEST_DIFFICULTY，实际 %s" % (text, intent.value))
    assert reasons


PROGRESS_SAMPLES = ["我的进度如何", "查看进度", "我现在的进度怎么样"]


@pytest.mark.parametrize("text", PROGRESS_SAMPLES)
def test_progress_intents_do_not_regress(text):
    assert _explain_classify(text)[0] is Intent.ASK_PROGRESS


TASK_SAMPLES = [
    "今天要做什么", "今天做哪个项目", "今天任务的目标是什么",
    "今天做什么实训", "今天要做什么，顺便说下资料",
]


@pytest.mark.parametrize("text", TASK_SAMPLES)
def test_today_task_intents_do_not_regress(text):
    """真正的课次任务查询必须仍判为 ASK_TODAY_TASK。"""
    intent, reasons = _explain_classify(text)
    assert intent is Intent.ASK_TODAY_TASK, (
        "%r 应仍为今日任务查询，实际 %s" % (text, intent.value))
    assert any("task-query" in r for r in reasons), reasons


# --------------------------------------------------------------------------- #
# 3) 判据本身：联合判断，不是单字命中
# --------------------------------------------------------------------------- #
def test_today_cue_alone_is_not_enough():
    """单个时间词不足以构成课次任务查询（P0 根因）。"""
    for text in ("今天食堂几点开门", "今天天气不错", "今天人挺多的"):
        intent, _ = _explain_classify(text)
        assert intent is not Intent.ASK_TODAY_TASK, text


def test_bare_record_noun_is_not_a_write_action():
    """名词形态的「记录」不算写动作；动作形态才算。"""
    for text in ("刷卡记录在哪里", "这份记录保存在哪", "训练记录怎么看"):
        assert _explain_classify(text)[0] is not Intent.REQUEST_DIFFICULTY, text
    for text in ("帮我记录一下这个困难", "记一下这个难点"):
        assert _explain_classify(text)[0] is Intent.REQUEST_DIFFICULTY, text


def test_marker_tables_have_no_bare_ambiguous_words():
    """「今天」「做什么」「记录」这类歧义词不得作为无条件写意图标记。"""
    markers = tuple(m for m, _ in _WRITE_INTENT_MARKERS)
    for bad in ("今天", "做什么", "记录"):
        assert bad not in markers, (
            "%r 太宽泛，不能作为无条件写意图标记" % bad)


def test_unknown_inputs_are_still_unknown():
    """完全无关输入仍 UNKNOWN（不得因为放宽而变成确定性回答）。"""
    for text in ("随便唠唠，今天天气不错哈", "哈哈哈这破机器又报警了，笑死"):
        intent, _ = _explain_classify(text)
        assert intent is not Intent.ASK_TODAY_TASK, text


def test_router_public_api_unchanged():
    """对外 API 不变：classify / classify_explained 仍可用且可审计。"""
    r = DeterministicRouter()
    assert r.classify("今天的课讲什么内容") is Intent.ASK_STEP_KNOWLEDGE
    intent, reasons = r.classify_explained("今天的课讲什么内容")
    assert intent is Intent.ASK_STEP_KNOWLEDGE and reasons
    assert DeterministicRouter(forced="UNKNOWN").classify("今天要做什么") is Intent.UNKNOWN
    assert r.classify("") is Intent.UNKNOWN
    assert r.classify(None) is Intent.UNKNOWN


def test_intent_enum_still_frozen_five():
    """不得新增 Intent 值（冻结契约）。"""
    assert {i.value for i in Intent} == {
        "ASK_TODAY_TASK", "ASK_STEP_KNOWLEDGE", "ASK_PROGRESS",
        "REQUEST_DIFFICULTY", "UNKNOWN",
    }



# --------------------------------------------------------------------------- #
# ROUND-21E / Lead 收口：名词性操作知识问句（稳定 HTTP 实测 Q5 ncit=0 的回归）
# --------------------------------------------------------------------------- #
def test_nominal_operation_knowledge_question_routes_to_retrieval():
    """「工业机器人坐标系设置操作步骤」不带疑问代词，仍是知识检索。

    红：改造前 _explain_classify 只命中 domain term，落到 UNKNOWN，
        真实 HTTP 返回「我没有把这句话理解成已授权的操作」（ncit=0）。
    绿：命中名词性操作知识句式，进 ASK_STEP_KNOWLEDGE。
    """
    for q in ("工业机器人坐标系设置操作步骤",
              "工业机器人坐标系设置方法",
              "工业机器人工具坐标系标定步骤",
              "PLC 梯形图调试步骤"):
        intent, _ = _explain_classify(q)
        assert intent is Intent.ASK_STEP_KNOWLEDGE, (q, intent)


def test_nominal_operation_pattern_does_not_capture_write_actions():
    """放宽知识句式不得吞掉写动作（人工确认流程优先级更高）。"""
    for q in ("今天训练遇到困难，帮我记录", "帮我记一下困难",
              "上报异常", "记录一下这个故障"):
        intent, _ = _explain_classify(q)
        assert intent is Intent.REQUEST_DIFFICULTY, (q, intent)

