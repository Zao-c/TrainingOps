# -*- coding: utf-8 -*-
"""ROUND-21E / Agent B —— P3 novel-term 误拒修复回归测试。

背景（Round 21-D 定位的 P3）：
  find_novel_term_spans() 把 DF<=50 的 bigram 连成「新词」，于是
  「雷雨天巡视穿什么？」里的 天巡=0 / 视穿=0 / 穿什=0 这些**分词接缝**
  被合并成「雷雨天巡视穿什」，判 NOVEL_TERM_NOT_IN_CORPUS 而拒答。
  而 GT 证据其实排候选第 1 位 —— 这是误拒，不是无答案。

修复原理（两段）：
  1) 剥接缝尾巴：跨度末字若与右邻字组成语料中**不稀有**的 bigram
     （如「什么」），说明跨度切在真实词中间，剥掉;
  2) 要求连续全零核心：真正的新词必须有一处连续、完整不出现在语料里的
     bigram 链，且长度 >= NOVEL_CORE_MIN_CHARS。

两层测试：
  A. 纯函数层（注入 fake corpus_df）：锁住判据逻辑，不依赖数据库;
  B. 真实库层（assets/real/library.db）：锁住端到端行为 + 安全阀不放宽。
"""
from __future__ import annotations

import os

import pytest

from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")
CODE_NOVEL = RET.EVIDENCE_CODE_NOVEL_TERM


def _skip_if_no_db():
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db not available in this checkout")


def _svc():
    return RealLibraryRAGService(
        TrustedContext.from_session("u-r21e-b", "student", "TENANT-SYN",
                                    ["C1-SYN"], "TRC-21EB", "REQ-21EB"),
        db_path=REAL_DB,
        material_scope=MaterialScope(course_codes=("ELEC", "RAG-V1", "ROB-OP",
                                                   "PLAN-918", "ROB-OFL")))


# ===================================================================== #
# A) 纯函数层：接缝不能被当成新词
# ===================================================================== #
def _df_from(map_, default=100):
    """构造 corpus_df：map_ 里给出的 token 用指定 DF，其余用 default。"""
    def df(tok):
        return map_.get(tok, default)
    return df


def test_suffix_formed_by_high_frequency_word_is_trimmed():
    """跨度末字与右邻字组成高频词 -> 判为分词接缝，不判新词。"""
    # 「天巡」「视穿」「穿什」都不存在，但「什么」极常见
    df = _df_from({"雷雨": 2, "雨天": 1, "巡视": 436, "什么": 2605,
                   "天巡": 0, "视穿": 0, "穿什": 0}, default=0)
    spans = RET.find_novel_term_spans("雷雨天巡视穿什么？", corpus_df=df)
    assert spans == [], "分词接缝不得被判为新词: %r" % (spans,)


def test_seam_threshold_is_two_hundred():
    """接缝阈值常量为 200（50 会把真实库外词边界也剥掉，导致误答上升）。"""
    assert RET.SEAM_TRIM_DF == 200


def test_low_frequency_boundary_is_not_a_seam():
    """右邻 bigram 只是「不稀有」但不高频时，不得当成接缝放行。"""
    # 「寿命」DF=70：低于接缝阈值 200，所以「谐波减速器设计寿」不会被剥
    df = _df_from({"谐波": 22, "波减": 42, "减速": 28, "速器": 11, "器设": 34,
                   "设计": 1219, "计寿": 0, "寿命": 70}, default=100)
    df2 = lambda t: 0 if t == "计寿" else df(t)
    trimmed = RET._seam_trimmed_seg("谐波减速器设计寿", "谐波减速器设计寿命", 7, df2)
    assert trimmed == "谐波减速器设计寿", trimmed


def test_genuine_out_of_corpus_term_is_still_detected():
    """真正的库外术语（连续多字全零核心）仍必须被抓到。

    注意夹具必须 default=0（真语料里「液氮杜瓦瓶」整串确实不存在），
    否则整串会被判成「语料中存在」，判据会正确地不判它为新词。
    """
    df = _df_from({"的": 5000, "容量": 329, "是": 4000, "多少": 512,
                   "瓶的": 5, "的容": 39, "量是": 44, "是多": 200}, default=0)
    spans = RET.find_novel_term_spans("液氮杜瓦瓶的容量是多少", corpus_df=df)
    assert spans, "真实库外术语不得漏判"
    assert any("液氮" in s or "杜瓦" in s for s in spans), spans


def test_seam_trim_is_iterative():
    """连续多个接缝字应一次剥干净（循环剥离）。

    「雷雨天巡视穿什」后接「么」：末字「什」+「么」=「什么」(2605) -> 剥「什」；
    新末字「穿」+「什」=「穿什」(0) -> 停 -> 「雷雨天巡视穿」。
    """
    df = _df_from({"什么": 2605, "穿什": 0}, default=300)
    assert (RET._seam_trimmed_seg("雷雨天巡视穿什", "雷雨天巡视穿什么", 7, df)
            == "雷雨天巡视穿")


def test_seam_trim_only_applies_to_cjk():
    """非中文不参与接缝判定（中英混排另由 has_ascii_mix 负责）。"""
    df = _df_from({"AB": 500, "BC": 500, "CD": 0}, default=0)
    assert RET._seam_trimmed_seg("ABCD", "ABCD中", 4, df) == "ABCD"


def test_novel_span_min_chars_unchanged():
    """跨度最短长度不变（本轮不调整该阈值）。"""
    assert RET.NOVEL_SPAN_MIN_CHARS == 3


def test_no_probe_means_no_judgement():
    """没有语料探针时 fail open（不得凭空判新词）。"""
    assert RET.find_novel_term_spans("任意问句", corpus_df=None) == []


# ===================================================================== #
# B) 真实库层：3 条已知误拒必须修复（E-G14）
# ===================================================================== #
@pytest.mark.parametrize("query", [
    "雷雨天巡视室外高压设备要穿什么",
    "雷雨天巡视室外高压设备要穿什么、要离哪些设备远一点",
    "开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证",
])
def test_known_false_rejections_are_fixed(query):
    """3 条 GT 排第 1 位的样本必须恢复检索（不再被判库外新词）。"""
    _skip_if_no_db()
    r = _svc().search(query, "TV-SYN-001", top_k=None)
    obs = r.get("rag_multipath_abstain") or {}
    assert obs.get("code") != CODE_NOVEL, (
        "仍被 novel-term 判据误拒: %s -> %s" % (query, obs.get("code")))
    assert r["citations"], "该问句有真实证据，不得 0 引用: %s" % query
    assert r["resolved"] is True


@pytest.mark.parametrize("query", [
    "雷雨天巡视穿什么？",
    "巡视室外高压设备要穿什么？",
    "雷雨天要穿绝缘靴吗？",
])
def test_minimal_reproduction_cases_answer(query):
    """最小复现：修复前第一句拒答，后两句正常。现在三句都必须正常。"""
    _skip_if_no_db()
    r = _svc().search(query, "TV-SYN-001", top_k=None)
    assert r["citations"], "最小复现样本被误拒: %s" % query


# ===================================================================== #
# C) 安全阀不得下降（E-G15）—— 红→绿锁死
# ===================================================================== #
@pytest.mark.parametrize("query", [
    "XYZ-9999 报警 E999 怎么处理",
    "KR 1000 titan 的负载是多少",
    "液氮杜瓦瓶的容量是多少",
    "液氮杜瓦瓶真空度低于多少必须重新抽真空",
    "报警码 7A3F 对应的伺服驱动器故障怎么复位",
    "HX-8800 型焊接机器人的焊接电流标定参数是多少",
    "超导磁悬浮车间的安全距离是多少",
    "反重力推进器的功率是多少",
])
def test_out_of_corpus_still_abstains(query):
    """虚构型号 / 库外参数仍然必须拒答（修复只针对分词接缝，不放宽安全阀）。"""
    _skip_if_no_db()
    r = _svc().search(query, "TV-SYN-001", top_k=None)
    assert r["citations"] == [], (
        "库外问句仍被放行（安全阀下降）: %s -> %r"
        % (query, [c.get("chunk_id") for c in r["citations"]]))
    assert r["resolved"] is False
    obs = r.get("rag_multipath_abstain") or {}
    assert obs.get("abstain") is True
    assert obs.get("code"), "拒答必须给出可审计 code"


def test_fabricated_model_still_rejected_with_entity_code():
    """虚构型号必须仍以实体判据拒答（不是靠 novel 判据蒙对的）。"""
    _skip_if_no_db()
    r = _svc().search("XYZ-9999 报警 E999 怎么处理", "TV-SYN-001", top_k=None)
    obs = r.get("rag_multipath_abstain") or {}
    assert obs.get("abstain") is True
    assert obs.get("code") in (RET.EVIDENCE_CODE_ENTITY_NOT_IN_CORPUS,
                               RET.EVIDENCE_CODE_MODEL_NOT_IN_CORPUS), obs.get("code")


def test_normal_questions_are_not_rejected_by_novel_rule():
    """常规问句不得被 novel 判据误拒（零回归）。"""
    _skip_if_no_db()
    for q in ("示教器是什么", "二极管为啥只能一个方向通电",
              "9V 电源点亮 LED 压降按多少算", "报警码 10036 是什么意思",
              "工件坐标系如何标定", "急停按钮的作用"):
        r = _svc().search(q, "TV-SYN-001", top_k=None)
        obs = r.get("rag_multipath_abstain") or {}
        assert obs.get("code") != CODE_NOVEL, (q, obs.get("code"))
        assert r["citations"], "正常问句被误拒: %s" % q
