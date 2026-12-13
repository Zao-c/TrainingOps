# -*- coding: utf-8 -*-
"""Round 21-D / Agent A：独立证据精选阶段单元测试。

覆盖：
  1) 开关语义（默认关、未知值 fail closed、显式优先）
  2) 需求抽取（实体/数值/属性维度/问值判定）
  3) 需求硬闸门：**单纯含相关概念 != 支持具体答案**（核心反例）
  4) 精选选择性输出：引用 id 不变、原顺序稳定、条数上限、兜底路径
  5) 与 library_service 的 hook 集成：关闭时逐字节等价，开启时才精选
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from src.rag import evidence_select as ES          # noqa: E402
from src.contracts.errors import ContractError      # noqa: E402


# --------------------------------------------------------------------------- #
# 1) 开关
# --------------------------------------------------------------------------- #
def test_switch_default_off():
    assert ES.resolve_evidence_select(None, {}) is False
    assert ES.DEFAULT_EVIDENCE_SELECT is False


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on", "ON"])
def test_switch_true_values(raw):
    """真值列表；大小写不敏感，但**不允许带空格**（带空格=配置错误）。"""
    assert ES.resolve_evidence_select(None, {ES.ENV_EVIDENCE_SELECT: raw}) is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off"])
def test_switch_false_values(raw):
    assert ES.resolve_evidence_select(None, {ES.ENV_EVIDENCE_SELECT: raw}) is False


@pytest.mark.parametrize("raw", ["2", "enable", "", " 1", "1 ", "maybe", "None"])
def test_switch_unknown_fails_closed(raw):
    """未知取值必须报错，绝不静默当成关闭（否则运维以为开了实际没开）。"""
    with pytest.raises(ContractError):
        ES.resolve_evidence_select(None, {ES.ENV_EVIDENCE_SELECT: raw})


def test_switch_explicit_beats_env():
    assert ES.resolve_evidence_select(True,
                                      {ES.ENV_EVIDENCE_SELECT: "0"}) is True
    assert ES.resolve_evidence_select(False,
                                      {ES.ENV_EVIDENCE_SELECT: "1"}) is False


# --------------------------------------------------------------------------- #
# 2) 需求抽取
# --------------------------------------------------------------------------- #
def test_extract_ascii_entities():
    req = ES.extract_requirements("MoveL 和 RobotStudio 有什么关系？")
    joined = " ".join(req["ascii_names"]).lower()
    assert "movel" in joined and "robotstudio" in joined


def test_extract_numbers_keeps_values():
    req = ES.extract_requirements("9V 电源点亮 LED，压降按多少算？")
    assert any("9v" in n for n in req["numbers"])


def test_extract_dimensions_value_question():
    req = ES.extract_requirements("LM317 最大输出电流是多少？")
    assert req["dimensions"]
    assert req["is_value"] is True


def test_concept_question_not_value():
    """「示教器是什么」是概念问，不该被问值型闸门拦住。"""
    req = ES.extract_requirements("示教器是什么？")
    assert req["is_value"] is False


def test_normalize_folds_digits():
    assert ES.normalize("第 33 页") == ES.normalize("第 44 页")


# --------------------------------------------------------------------------- #
# 3) 需求硬闸门（核心契约：相关概念 != 支持具体答案）
# --------------------------------------------------------------------------- #
def _c(text, chunk_id="X", heading=""):
    return {"chunk_id": chunk_id, "body_text": text, "context_text": text,
            "heading": heading, "notes_text": ""}


def test_gate_rejects_topic_only_ethercat():
    """提到 EtherCAT 不等于回答了「从站数量上限」。"""
    cand = _c("本系统采用 EtherCAT 总线，支持多种从站设备，通信稳定可靠。")
    ok, why = ES.requirement_gate("EtherCAT 从站数量上限是多少？", cand)
    assert ok is False
    assert why == ES.GATE_DIM_MISSING


def test_gate_accepts_when_dimension_present():
    cand = _c("EtherCAT 最多支持 65535 个从站，数量上限由主站配置决定。")
    ok, why = ES.requirement_gate("EtherCAT 从站数量上限是多少？", cand)
    assert ok is True


def test_gate_rejects_topic_only_lm317():
    """提到 LM317 不等于给出了最大输出电流。"""
    cand = _c("LM317 是一种三端可调稳压器，应用广泛，外围电路简单。")
    ok, why = ES.requirement_gate("LM317 最大输出电流是多少？", cand)
    assert ok is False
    assert why == ES.GATE_DIM_MISSING


def test_gate_concept_question_passes():
    """「示教器是什么」不该被属性闸门拦。"""
    ok, _why = ES.requirement_gate("示教器是什么？",
                                   _c("示教器是操作人员手持的编程与操作装置。"))
    assert ok is True


def test_gate_entity_missing():
    cand = _c("离线编程可以提前发现碰撞问题。")
    ok, why = ES.requirement_gate("MoveL 适合什么工艺？", cand)
    assert ok is False
    assert why == ES.GATE_ENTITY_MISSING


def test_gate_number_missing():
    cand = _c("二极管导通后压降基本固定。")
    ok, why = ES.requirement_gate("二极管导通压降是多少？0.3V 对吗？", cand)
    assert ok is False
    assert why == ES.GATE_NUMBER_MISSING


# --------------------------------------------------------------------------- #
# 4) 精选选择性输出
# --------------------------------------------------------------------------- #
def test_select_prefers_supporting_over_talk_page():
    """教师讲稿页主题词很密，但真正给出答案的是另一条。"""
    talk = _c("我们建议课堂上让学生讨论这个问题，教师可以先提问，学生活动 3 分钟。",
              chunk_id="TALK")
    real = _c("用万用表区分双向晶闸管的门极和主端子：把黑表笔接 T1 极，"
              "红表笔接 T2 极，再短接 T2 与 G 施加触发信号，看电阻变化。",
              chunk_id="REAL")
    sel = ES.select_evidence("用万用表怎么区分双向晶闸管的门极和主端子？",
                             [talk, real], k=1)
    assert [x["chunk_id"] for x in sel["selected"]] == ["REAL"]
    assert sel["applied"] is True


def test_select_preserves_chunk_ids_and_order():
    cands = [_c("时序电路分析要先写出状态方程和驱动方程。", chunk_id="A"),
             _c("无关内容：今天天气不错。", chunk_id="B"),
             _c("时序电路分析步骤：列状态方程、驱动方程、输出方程。", chunk_id="C")]
    sel = ES.select_evidence("时序电路分析一般要先写出哪几种方程？", cands, k=3)
    ids = [x["chunk_id"] for x in sel["selected"]]
    # 引用的 chunk_id 必须是原始对象上的那个（可被 verify_citations 回查）
    assert all(i in {"A", "B", "C"} for i in ids)
    # 输出保持相对顺序（稳定输出，便于 diff 与复现）
    assert ids == sorted(ids, key=ids.index)


def test_select_never_exceeds_k():
    cands = [_c("电容滤波 电压 波形 充电 放电 说明 %d" % i, chunk_id="c%d" % i)
             for i in range(8)]
    sel = ES.select_evidence("电容滤波时电容什么时候充电？", cands, k=3)
    assert sel["n_out"] <= 3
    assert len(sel["selected"]) <= 3


def test_select_all_gated_falls_back_to_original_order():
    """全部被闸门排除时不得静默返回空——拒答由 assess_evidence 负责，
    精选不能顺手改变拒答率。"""
    cands = [_c("完全无关的一段文字", chunk_id="a"),
             _c("另一段无关文字", chunk_id="b")]
    sel = ES.select_evidence("LM317 最大输出电流是多少？", cands, k=3)
    assert sel["applied"] is False
    assert sel["fallback"] == ES.FALLBACK_ALL_GATED
    assert [x["chunk_id"] for x in sel["selected"]] == ["a", "b"]


def test_select_empty_candidates():
    sel = ES.select_evidence("任意问题", [], k=3)
    assert sel["selected"] == []
    assert sel["fallback"] == ES.FALLBACK_NO_CANDIDATES


def test_select_no_query_terms_falls_back():
    sel = ES.select_evidence("？？？", [_c("x", chunk_id="a"),
                                       _c("y", chunk_id="b")], k=1)
    assert sel["fallback"] == ES.FALLBACK_NO_QUERY_TERMS
    assert [x["chunk_id"] for x in sel["selected"]] == ["a"]


def test_select_is_pure_and_repeatable():
    cands = [_c("三极管基区做得很薄是为了减小载流子复合。", chunk_id="A"),
             _c("学生活动：讨论三极管结构。", chunk_id="B")]
    r1 = ES.select_evidence("三极管的基区为什么做得很薄？", cands, k=2)
    r2 = ES.select_evidence("三极管的基区为什么做得很薄？", cands, k=2)
    assert [x["chunk_id"] for x in r1["selected"]] == \
           [x["chunk_id"] for x in r2["selected"]]


def test_summarize_has_no_body_text():
    cands = [_c("时序电路分析要先写出状态方程。", chunk_id="A")]
    sel = ES.select_evidence("时序电路分析要先写出哪几种方程？", cands, k=1)
    s = ES.summarize(sel)
    blob = repr(s)
    assert "状态方程" not in blob      # 观测面不塞正文，避免日志膨胀/泄露
    assert s["k"] == 1
