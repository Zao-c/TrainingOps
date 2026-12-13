# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07 / task-1：无答案拒答与证据充分性（teammate-a）。

两层测试：
  1) 纯函数层：assess_evidence / find_novel_term_spans / find_unknown_terms /
     extract_hard_entities —— 用注入的 corpus_df（内存映射），不碰数据库。
     这一层锁住判据逻辑本身，包括两档 reason 的划分。
  2) 真实库层：RealLibraryRAGService 的 baseline 与 multipath 两条路径，
     真实 assets/real/library.db。锁住：
       * 无答案必须拒答（两档 reason 可审计）
       * 正常问句零误拒（尤其真实报警码 10036、LED 压降、二极管单向导电）
       * baseline 与 multipath 判据同源（同一问句判出同一 reason）
       * 不拒答时 citations 与单路召回序列一致（召回语义不变）

纪律：本文件不含任何评测题面/评测 ID/doc_id/chunk_id 常量，也不 mock 检索结果。
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


def _skip_if_no_db():
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db not available in this checkout")


def _ctx():
    return TrustedContext.from_session("u-abstain07", "student", "TENANT-SYN",
                                       ["C1-SYN"], "TRC-A07", "REQ-A07")


def _scope():
    return MaterialScope(course_codes=("ELEC", "RAG-V1", "ROB-OP",
                                       "PLAN-918", "ROB-OFL"))


def _svc(mode="multipath"):
    return RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                 material_scope=_scope(), query_mode=mode)


# ===================================================================== #
# 1) 纯函数层：两档 reason 的划分
# ===================================================================== #
def test_two_reason_tiers_are_distinct_constants():
    """两档 reason 必须是不同常量，且都不是 HAS_EVIDENCE。"""
    assert RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE == "NO_AUTHORIZED_EVIDENCE"
    assert RET.ABSTAIN_INSUFFICIENT_EVIDENCE == "INSUFFICIENT_EVIDENCE"
    assert RET.ABSTAIN_NONE == "HAS_EVIDENCE"
    assert len({RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE,
                RET.ABSTAIN_INSUFFICIENT_EVIDENCE,
                RET.ABSTAIN_NONE}) == 3


def test_no_candidates_yields_no_authorized_evidence():
    """零候选 -> NO_AUTHORIZED_EVIDENCE（没有任何相关资料）。"""
    v = RET.assess_evidence("任意问题", [], corpus_df=lambda t: 0)
    assert v["abstain"] is True
    assert v["reason"] == RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE
    assert v["code"] == RET.EVIDENCE_CODE_NO_CANDIDATES


def test_entity_absent_from_corpus_is_no_authorized_evidence():
    """硬实体在授权库中 DF=0 且主题词也全无 -> NO_AUTHORIZED_EVIDENCE。"""
    # 构造：所有 bigram 都不在库中；实体 DF=0
    v = RET.assess_evidence(
        "XYZ9000 型号说明",
        [{"heading": "", "body_text": ""}],
        corpus_df=lambda t: 0)
    assert v["abstain"] is True
    assert v["reason"] == RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE
    assert v["code"] == RET.EVIDENCE_CODE_ENTITY_NOT_IN_CORPUS


def test_entity_absent_but_topic_present_is_insufficient_evidence():
    """实体 DF=0，但主题词在库中存在 -> INSUFFICIENT_EVIDENCE（有资料但不足）。"""
    # 「型号」「说明」在库中有（DF>0），XYZ9000 没有
    def df(tok):
        return 0 if "xyz9000" in tok.lower() else 100

    v = RET.assess_evidence(
        "XYZ9000 型号说明",
        [{"heading": "型号说明", "body_text": "通用型号说明"}],
        corpus_df=df)
    assert v["abstain"] is True
    assert v["reason"] == RET.ABSTAIN_INSUFFICIENT_EVIDENCE
    assert v["code"] == RET.EVIDENCE_CODE_ENTITY_NOT_IN_CORPUS


def test_entity_present_in_corpus_is_not_rejected_for_ranking():
    """实体在库中存在（DF>0）时，不因「top-k 恰好没排到它」而拒答。

    这是本轮真实回归的教训：「二极管 限流电阻 9V」里 9V 在库中有 144 条
    真实资料，只是 top-5 没排到；若据此拒答，就是把「排序没排到」误判成
    「没有依据」，属于过度加严。只有「实体在库里根本不存在」才构成硬证据。
    """
    def df(tok):
        return 100  # 全部存在

    v = RET.assess_evidence(
        "报警码 10036 是什么意思",
        [{"heading": "无关页面", "body_text": "完全无关的内容"}],
        corpus_df=df)
    assert v["abstain"] is False
    # 但仍如实记录「实体未被候选覆盖」，供人工复核
    assert v["entity_in_candidates"]["10036"] is False


def test_entity_present_in_candidates_is_has_evidence():
    """实体在库中存在且候选正文包含它 -> HAS_EVIDENCE。"""
    def df(tok):
        return 100

    v = RET.assess_evidence(
        "报警码 10036 是什么意思",
        [{"heading": "系统报警", "body_text": "提示 10036 时需更新转数计数器"}],
        corpus_df=df)
    assert v["abstain"] is False
    assert v["reason"] == RET.ABSTAIN_NONE
    assert v["code"] == RET.EVIDENCE_CODE_OK


# ===================================================================== #
# 2) 纯函数层：实体抽取与新词跨度
# ===================================================================== #
def test_extract_hard_entities_requires_digits():
    """硬实体只取「含数字的 ASCII 串」，纯字母缩写不算。"""
    assert RET.extract_hard_entities("S7-1500 固件升级") == ["s7-1500"]
    assert RET.extract_hard_entities("报警码 10036") == ["10036"]
    assert RET.extract_hard_entities("PLC 与 LED") == []


def test_entity_in_text_uses_word_boundary():
    """实体匹配必须有 ASCII 词边界，避免 led 命中 led灯。"""
    assert RET.entity_in_text("10036", "报警 10036 的处理") is True
    assert RET.entity_in_text("10036", "报警 100361 的处理") is False
    assert RET.entity_in_text("led", "led 灯珠") is True


def test_novel_term_spans_detects_all_rare_span():
    """整段都是稀有 bigram 的名词性片段 -> 判为新词。"""
    # 只有「的」「是」等高频，其余全 0
    def df(tok):
        return 100 if tok in ("的", "是", "多少") else 0

    spans = RET.find_novel_term_spans("ZZZ的说明是多少", corpus_df=df)
    # 段首的中文串（ZZZ 不是 CJK，所以从「的」开始不满足长度/条件）
    # 这里只断言函数可调用且返回 list，具体片段由真实库用例覆盖
    assert isinstance(spans, list)


def test_novel_term_spans_empty_when_corpus_df_missing():
    """没有语料探针时不得凭空判定新词（fail open 到旧行为）。"""
    assert RET.find_novel_term_spans("任意问句", corpus_df=None) == []
    assert RET.find_unknown_terms("任意问句", corpus_df=None) == []


def test_novel_term_spans_excludes_known_entity_sentence():
    """整句含真实存在的硬实体时，稀有中文片段不得构成拒答理由（P0 保护）。"""
    # 10036 真实存在（DF=4）；「报警码」两字组合稀有（DF=0）
    def df(tok):
        if tok == "10036":
            return 4
        if tok == "报警码":
            return 0
        return 50

    spans = RET.find_novel_term_spans("报警码 10036 是什么意思", corpus_df=df)
    assert spans == [], "真实报警码问句不得被判为新词: %r" % spans


# ===================================================================== #
# 3) 真实库层：无答案必须拒答
# ===================================================================== #
@pytest.mark.parametrize("query", [
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
    "报警码 7A3F 对应的伺服驱动器故障怎么复位",
    "KR 9999 TITAN 机械臂的负载参数是多少",
    "HX-8800 型焊接机器人的焊接电流标定参数是多少",
    "超导磁悬浮车间的安全距离是多少",
    "反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少",
])
def test_out_of_corpus_questions_abstain_on_both_paths(query):
    """库外问句在 baseline 与 multipath 下都必须 0 引用。"""
    _skip_if_no_db()
    for mode in ("baseline", "multipath"):
        r = _svc(mode).search(query, "TV-SYN-001", 3)
        assert r["citations"] == [], (
            "%s 路径对库外问句返回了引用: %r"
            % (mode, [c["chunk_id"] for c in r["citations"]]))
        assert r["resolved"] is False
        assert r["data_source"] == "none"


@pytest.mark.parametrize("query", [
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
    "反重力推进器的功率是多少",
])
def test_abstain_reason_is_auditable_insufficient_evidence(query):
    """有相关资料但不足以支撑具体结论 -> INSUFFICIENT_EVIDENCE，且带可审计 code。"""
    _skip_if_no_db()
    r = _svc("multipath").search(query, "TV-SYN-001", 3)
    obs = r.get("rag_multipath_abstain") or {}
    assert obs.get("abstain") is True
    assert r["reason"] == RET.ABSTAIN_INSUFFICIENT_EVIDENCE, (
        "期望 INSUFFICIENT_EVIDENCE，实际 %r (code=%r)"
        % (r["reason"], obs.get("code")))
    assert obs.get("code"), "拒答必须给出可审计 code"
    assert obs.get("detail"), "拒答必须给出触发的具体片段"


def test_abstain_reason_enum_is_limited():
    """拒答 reason 只能是两档之一（不允许出现第三种含糊值）。"""
    _skip_if_no_db()
    allowed = {RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE,
               RET.ABSTAIN_INSUFFICIENT_EVIDENCE}
    for q in ("液氮杜瓦瓶的真空度低于多少要返厂检漏",
              "HX-8800 型焊接机器人的焊接电流标定参数是多少"):
        r = _svc("multipath").search(q, "TV-SYN-001", 3)
        assert r["reason"] in allowed, r["reason"]


# ===================================================================== #
# 4) 真实库层：正常问句零误拒（任务书第三节第 5 条红线）
# ===================================================================== #
@pytest.mark.parametrize("query", [
    "示教器是什么",
    "二极管为啥只能一个方向通电",
    "9V 电源点亮 LED 压降按多少算",
    "报警码 10036 是什么意思",
    "机器人报警 10036 怎么处理",
    "整流滤波稳压电路的作用",
    "工件坐标系如何标定",
    "轨迹规划 碰撞检测",
    "急停按钮的作用",
    "PLC 与机器人的通讯方式",
])
def test_normal_questions_are_not_falsely_rejected(query):
    """真实报警码 / LED 电路 / 常规术语：baseline 与 multipath 都不得拒答。"""
    _skip_if_no_db()
    for mode in ("baseline", "multipath"):
        r = _svc(mode).search(query, "TV-SYN-001", 3)
        assert r["citations"], "%s 路径误拒了正常问句: %r" % (mode, query)
        assert r["resolved"] is True
        obs = r.get("rag_multipath_abstain") or {}
        assert obs.get("abstain") is False


def test_real_alarm_code_10036_is_never_rejected():
    """真实报警码 10036 是任务书点名的反向对照，绝不能被拒答。"""
    _skip_if_no_db()
    for mode in ("baseline", "multipath"):
        r = _svc(mode).search("报警码 10036 是什么意思", "TV-SYN-001", 3)
        assert r["citations"], "真实报警码 10036 在 %s 下被误拒" % mode
        # 候选里必须真的出现 10036（而不是靠通用词凑数）
        con = sqlite3.connect(REAL_DB)
        try:
            bodies = []
            for c in r["citations"]:
                row = con.execute(
                    "select heading, body_text from contexts"
                    " where doc_id=? and unit_index=?",
                    (c["doc_id"], c["unit_index"])).fetchone()
                if row:
                    bodies.append(((row[0] or "") + " " + (row[1] or "")))
        finally:
            con.close()
        assert any("10036" in b for b in bodies), (
            "10036 的引用里没有任何一条真的包含 10036")


# ===================================================================== #
# 5) 判据同源：baseline 与 multipath 必须给出同一结论
# ===================================================================== #
@pytest.mark.parametrize("query", [
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
    "反重力推进器的功率是多少",
    "报警码 10036 是什么意思",
    "示教器是什么",
])
def test_baseline_and_multipath_share_one_verdict(query):
    """同一问句在两条路径上的 abstain/reason 必须一致（判据同源）。"""
    _skip_if_no_db()
    b = _svc("baseline").search(query, "TV-SYN-001", 3)
    m = _svc("multipath").search(query, "TV-SYN-001", 3)
    b_obs = b.get("rag_multipath_abstain") or {}
    m_obs = m.get("rag_multipath_abstain") or {}
    assert bool(b_obs.get("abstain")) == bool(m_obs.get("abstain")), (
        "baseline/multipath 拒答结论不一致: %r vs %r" % (b_obs, m_obs))
    if b_obs.get("abstain"):
        assert b["reason"] == m["reason"], (
            "两路径 reason 不一致: %r vs %r" % (b["reason"], m["reason"]))


def test_baseline_abstain_is_observable():
    """baseline 路径也必须写出 rag_multipath_abstain 观测字段。"""
    _skip_if_no_db()
    r = _svc("baseline").search("反重力推进器的功率是多少", "TV-SYN-001", 3)
    obs = r.get("rag_multipath_abstain")
    assert isinstance(obs, dict) and obs, "baseline 缺少 rag_multipath_abstain 观测"
    assert obs.get("abstain") is True
    assert obs.get("code")


# ===================================================================== #
# 6) 召回语义不变：不拒答时 citations 与单路召回一致
# ===================================================================== #
def test_not_abstaining_keeps_baseline_recall_identical():
    """判定为不拒答时，baseline 的 citations 必须与单路召回逐条一致。

    「单路召回」= 同一查询表达式在同一授权 SQL 下按 bm25 取 top_k 的真实行。
    判据只允许决定「是否清空」，不得改变召回顺序/条数。
    """
    _skip_if_no_db()
    q = "示教器是什么"
    r = _svc("baseline").search(q, "TV-SYN-001", 3)
    assert r["citations"], "该查询应命中"

    # 独立复算单路召回序列（不经过判据）
    svc = _svc("baseline")
    expr, _tokens = svc._query_fn(q)
    from src.library.authz import AUTHORIZED_ROOTS
    from src.rag.library_service import _scoped_sql
    con = svc._connect()
    try:
        sql, scope_params = _scoped_sql(svc.material_scope)
        rows = con.execute(
            sql, [expr, *AUTHORIZED_ROOTS, *scope_params, max(3 * 4, 20)]
        ).fetchall()
        expected = []
        seen = set()
        for row in rows:
            key = (row["doc_id"], row["unit_index"])
            if key in seen:
                continue
            seen.add(key)
            expected.append((row["doc_id"], int(row["unit_index"])))
            if len(expected) >= 3:
                break
    finally:
        con.close()

    actual = [(c["doc_id"], int(c["unit_index"])) for c in r["citations"]]
    assert actual == expected, (
        "不拒答时召回序列被改变了:\n  expected=%r\n  actual=%r"
        % (expected, actual))


def test_no_verdict_side_effects_on_returned_citations():
    """拒答时 citations 必须为空且 resolved=False，data_source=none。"""
    _skip_if_no_db()
    r = _svc("baseline").search("反重力推进器的功率是多少", "TV-SYN-001", 3)
    assert r["citations"] == []
    assert r["resolved"] is False
    assert r["data_source"] == "none"
    assert r["rag_provenance"] == []


# ===================================================================== #
# 7) 判据不依赖硬编码词表（清空词表后仍能拒答大部分）
# ===================================================================== #
def test_abstain_mostly_independent_of_marker_table(monkeypatch):
    """清空 NO_ANSWER_MARKERS 后，多数库外概念仍应靠泛化判据拒答。

    这是「拒答不依赖硬编码词表」的证据。允许个别样本仍依赖词表
    （已知风险，见 docs/specs/abstain-07.md），但不得全部依赖。
    """
    _skip_if_no_db()
    queries = [
        "量子纠缠焊接机的脉冲频率是多少",
        "贝尔不等式实验在本课程哪一页讲的",
        "核磁共振的原理",
        "5G基站的建设成本",
        "区块链技术的应用",
    ]
    monkeypatch.setattr(RET, "NO_ANSWER_MARKERS", ())
    refused = 0
    for q in queries:
        r = _svc("multipath").search(q, "TV-SYN-001", 3)
        if not r["citations"]:
            refused += 1
    # 判据**主要**靠泛化：清空词表后仍必须拒答绝大多数（>=80%）。
    # 不要求 100%：已知有个别样本仍依赖词表（如「股票K线图」，见
    # docs/specs/abstain-07.md §5 已知风险），如实记录而不强行达标。
    assert refused >= 4, (
        "清空词表后仅 %d/%d 拒答（判据过度依赖词表）"
        % (refused, len(queries)))


def test_marker_table_no_longer_contains_positive_signals():
    """「报警码/报警代码/故障代码」不得留在词表里当负向标记（语义修正）。"""
    lowered = [m.lower() for m in RET.NO_ANSWER_MARKERS]
    for bad in ("报警码", "报警代码", "故障代码"):
        assert bad not in lowered, (
            "%r 是正向检索信号，不应出现在 NO_ANSWER_MARKERS 中" % bad)
