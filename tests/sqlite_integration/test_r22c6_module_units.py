# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：retrieval 拆分后各子模块的单元测试。

这个文件锁住三件事：
  1) **职责边界**：每个子模块只做自己那一层的事（不偷偷查库、不偷偷改排序）；
  2) **常量注入契约**：`retrieval.NO_ANSWER_MARKERS = ()` 这类 monkeypatch
     必须立即对子模块生效（历史上这条被 test_abstain_07 用来证明
     "拒答不依赖硬编码词表"）；
  3) **等价委托**：retrieval.py 上的公开函数必须与子模块实现给出相同结果。

这里不重复 test_r22c6_retrieval_equivalence.py 的"重构前后逐字节对照"，
只测拆分后每个模块自身的行为。
"""
from __future__ import annotations

import inspect

import pytest

from src.rag import retrieval as RET
from src.rag.query_units import entities as ENT
from src.rag.query_units import fts_expr as FTS
from src.rag.query_units import fusion as FUS
from src.rag.query_units import query_norm as QN


# ---------------------------------------------------------------------------
# 1) query_norm：纯字符串层，不依赖任何模块级常量
# ---------------------------------------------------------------------------
def test_query_norm_is_pure_string_layer():
    """normalize_query 不读全局常量（全部经参数传入）。"""
    src = inspect.getsource(QN.normalize_query)
    assert "STOPWORD_CHARS" not in src
    assert "COLLOQUIAL_TEMPLATES" not in src
    # 显式注入时行为可预期
    assert QN.normalize_query("怎么理解 二极管",
                              colloquial_templates=("怎么理解",),
                              stopword_chars=frozenset("的")) == "二极管"


def test_alias_map_is_longest_first_and_matches_legacy():
    """别名表必须"最长优先"，且顺序与 retrieval 对外暴露的一致。"""
    amap = QN.build_alias_map(RET.DOMAIN_TERMS)
    lens = [len(a) for a, _t in amap]
    assert lens == sorted(lens, reverse=True), "别名表未按长度降序"
    assert amap == RET._ALIAS_MAP


def test_find_anchors_dedupes_and_keeps_order():
    """锚点去重且保持"最长别名优先"带来的顺序。"""
    found = QN.find_anchors("KCL 和 基尔霍夫电流定律 都提到 二极管", RET._ALIAS_MAP)
    assert found.count("基尔霍夫电流定律") == 1
    # 与 retrieval 的公开入口一致
    assert found == RET.find_anchors("KCL 和 基尔霍夫电流定律 都提到 二极管")


@pytest.mark.parametrize("token,expected", [
    ("", 0.0),
    ("a", 0.0),
    ("AB", 1.2),
    ("二极管", 1.5),      # 领域术语内 -> 锚点加成
    ("的老师", 0.0),      # 含停用字
    ("六轴", 1.0),
])
def test_quality_score_rules(token, expected):
    assert RET.quality_score(token) == expected


def test_ascii_tokens_dedupes_and_lowercases():
    assert QN.ascii_tokens("IRB2600 和 irb2600 还有 9V") == [
        "irb2600", "9v"]


# ---------------------------------------------------------------------------
# 2) fts_expr：只产表达式，不碰数据库、不看授权
# ---------------------------------------------------------------------------
def test_fts_expr_module_does_not_touch_db_or_authz():
    """表达式层不得 import 任何数据库/授权模块。"""
    src = inspect.getsource(FTS)
    for bad in ("sqlite3", "sqlalchemy", "src.authz", "scope_conditions",
                "src.rag.library_service"):
        assert bad not in src, "表达式层越界依赖: " + bad


def test_build_fts_query_delegates_to_retrieval():
    t = RET._bind_terms()
    for q in ("二极管", "IRB2600 负载", "量子纠缠焊接机", ""):
        assert FTS.build_fts_query(q, terms=t) == RET.build_fts_query(q)


def test_baseline_is_the_library_oracle():
    """baseline_fts_query 必须原样委托库函数（A/B 对照的唯一基准）。"""
    from src.library.search import _fts_query
    for q in ("二极管 限流电阻", "E1024 报警"):
        assert FTS.baseline_fts_query(q) == _fts_query(q)


def test_scored_columns_default_is_empty_meaning_all_columns():
    assert FTS.SCORED_COLUMNS == ()
    assert FTS.column_filter(()) == ""
    assert FTS.column_filter(("heading", "body")) == "{heading body} : "


# ---------------------------------------------------------------------------
# 3) fusion：只处理已过滤候选，不重拼 SQL
# ---------------------------------------------------------------------------
def test_fusion_module_does_not_touch_db_or_authz():
    """融合层只处理已过滤候选：不得 import 数据库或授权模块。

    只查 **import 语句**（而不是整份源码文本）——docstring 里提到
    "不放宽 scope_conditions" 是说明，不是依赖。
    """
    import ast
    tree = ast.parse(inspect.getsource(FUS))
    mods = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods.extend(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            mods.append(n.module or "")
    for m in mods:
        for bad in ("sqlite3", "sqlalchemy", "src.authz"):
            assert bad not in m, "融合层越界依赖: " + m


def test_content_key_includes_course_code():
    """不同课程相似文档绝不合并权限。"""
    h = {"heading": "同一标题", "body_text": "同一段正文"}
    assert FUS.content_key(dict(h, course_code="ELEC")) != FUS.content_key(
        dict(h, course_code="ROB-OP"))


def test_bm25_missing_rank_is_negative_infinity():
    assert FUS.bm25({}) == float("-inf")
    assert FUS.bm25({"rank": "not-a-number"}) == float("-inf")
    assert FUS.bm25({"rank": -1.5}) == -1.5


def test_rrf_score_formula():
    assert FUS.rrf_score([1]) == 1.0 / 61
    assert abs(FUS.rrf_score([1, 2]) - (1.0 / 61 + 1.0 / 62)) < 1e-12


def test_fusion_rejects_unknown_strategy():
    with pytest.raises(ValueError):
        FUS.fuse_candidates({}, fusion="nope")


def test_sort_is_deterministic_on_ties():
    """分数相同的候选必须按 (doc_id, unit_index) 稳定排序。"""
    hits = [
        {"doc_id": "b", "unit_index": 0, "rank": -1.0, "heading": "x",
         "body_text": "y", "course_code": "E"},
        {"doc_id": "a", "unit_index": 0, "rank": -1.0, "heading": "x",
         "body_text": "y", "course_code": "E"},
    ]
    # union_bm25 用 bm25 绝对分；两条同分时排序键的 (doc_id, unit_index) 必须生效。
    out = FUS.fuse_candidates({FUS.ROUTE_BASELINE: hits},
                              fusion=FUS.FUSION_UNION_BM25)
    assert [(h["doc_id"], h["unit_index"]) for h in out["hits"]] == [
        ("a", 0), ("b", 0)], "同分时必须按 (doc_id, unit_index) 稳定排序"
    # 换个输入顺序，结果不变（排序与输入顺序无关）
    out2 = FUS.fuse_candidates({FUS.ROUTE_BASELINE: list(reversed(hits))},
                               fusion=FUS.FUSION_UNION_BM25)
    assert [h["doc_id"] for h in out2["hits"]] == ["a", "b"]


def test_dedupe_merges_same_content_but_keeps_real_ids():
    hits = [
        {"doc_id": "d1", "unit_index": 0, "rank": -9.0, "heading": "示教器",
         "body_text": "示教器是手持设备", "course_code": "ELEC",
         "chunk_id": "REAL-d1-0"},
        {"doc_id": "d2", "unit_index": 3, "rank": -8.0, "heading": "示教器",
         "body_text": "示教器是手持设备", "course_code": "ELEC",
         "chunk_id": "REAL-d2-3"},
    ]
    out = FUS.dedupe_candidates(hits)
    assert len(out["representatives"]) == 1
    rep = out["representatives"][0]
    # 保留 bm25 更高的那条的**真实** id：-8 比 -9 更接近 0，因此代表是 d2-3。
    assert rep["chunk_id"] == "REAL-d2-3"
    assert rep["doc_id"] == "d2"
    assert rep["merged_from_count"] == 2
    # by_content_merged 统计的是 duplicates 条目数：先记 d1，换代表时又记一次旧代表。
    assert out["by_content_merged"] == 2
    doc_ids = [d["doc_id"] for d in out["duplicates"]]
    assert "d1" in doc_ids, "被合并掉的副本必须带自己的真实 doc_id"


# ---------------------------------------------------------------------------
# 4) entities：判据不碰数据库，语料探针必须注入
# ---------------------------------------------------------------------------
def test_entities_module_does_not_touch_db():
    src = inspect.getsource(ENT)
    for bad in ("sqlite3", "sqlalchemy", "src.library.db"):
        assert bad not in src, "判据层越界依赖: " + bad


def test_no_probe_fails_open_not_closed():
    """corpus_df=None 表示"没有探针"，必须 fail open（不下结论）。"""
    assert ENT.find_unknown_terms("液氮杜瓦瓶", corpus_df=None) == []
    assert ENT.find_out_of_corpus_entities("液氮杜瓦瓶", corpus_df=None) == []
    assert ENT.find_novel_term_spans("液氮杜瓦瓶", corpus_df=None) == []
    assert ENT.phrase_in_corpus("kr 1000 titan", None) is True


def test_extract_hard_entities_requires_a_digit():
    assert ENT.extract_hard_entities("10036 报警") == ["10036"]
    assert ENT.extract_hard_entities("PLC 和 LED") == []   # 纯字母不算硬实体
    assert ENT.extract_hard_entities("S7-1500") == ["s7-1500"]


def test_model_phrases_build_adjacent_windows():
    ph = ENT.extract_model_phrases("KR 1000 titan 的负载")
    assert "kr 1000 titan" in ph
    assert "kr 1000" in ph


def test_entity_in_text_uses_word_boundary():
    """边界规则只排除 **ASCII** 字母数字粘连，中文相邻不算粘连（既有语义）。"""
    assert ENT.entity_in_text("led", "leds") is False       # ASCII 粘连 -> 不命中
    assert ENT.entity_in_text("led", "the led is on") is True


def test_strip_leading_filler_is_multi_layer():
    assert ENT.strip_leading_filler("还有就是另外反重力推进器") == "反重力推进器"


def test_assess_evidence_requires_plan_builder():
    """assess_evidence 的 plan 构造必须由调用方注入（不内建第二份）。"""
    with pytest.raises(TypeError):
        ENT.assess_evidence("问题", [], corpus_df=lambda t: 0)


# ---------------------------------------------------------------------------
# 5) 常量注入契约（最关键的一条）
# ---------------------------------------------------------------------------
def test_monkeypatching_no_answer_markers_reaches_submodules(monkeypatch):
    """retrieval.NO_ANSWER_MARKERS 被改后，表达式构造必须立刻看到新值。

    真实用途：test_abstain_07 用这个开关证明"拒答不依赖硬编码词表"。
    若子模块持有导入期快照，这条开关会静默失效。
    """
    q = "量子纠缠焊接机的脉冲频率是多少"
    before = RET.build_fts_query(q)
    monkeypatch.setattr(RET, "NO_ANSWER_MARKERS", ())
    after = RET.build_fts_query(q)
    assert before != after, ("清空词表后表达式未变化 -> 子模块用了导入期快照")
    assert before == ("", []), "命中库外标记且无锚点时必须返回空表达式"


def test_monkeypatching_stopwords_reaches_submodules(monkeypatch):
    monkeypatch.setattr(RET, "STOPWORD_CHARS", frozenset())
    t = RET._bind_terms()
    assert "的" not in RET._bind_terms().stopword_chars
    assert FTS.build_fts_query("的二极管", terms=t) == RET.build_fts_query("的二极管")


def test_retrieval_public_functions_delegate_to_submodules():
    """公开函数是委托，不是第二份实现。"""
    q = "二极管 限流电阻 9V"
    assert RET.build_fts_query(q) == FTS.build_fts_query(q, terms=RET._bind_terms())
    assert RET.find_anchors(q) == QN.find_anchors(q, RET._ALIAS_MAP)
    assert RET.extract_hard_entities(q) == ENT.extract_hard_entities(q)
    assert RET.extract_model_phrases(q) == ENT.extract_model_phrases(q)


def test_constants_remain_literals_in_retrieval_source():
    """DOMAIN_TERMS / NO_ANSWER_MARKERS 必须仍是字面量（静态审查闸门）。"""
    import ast
    import os
    path = os.path.join(os.path.dirname(RET.__file__), "retrieval.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    found = {}
    for n in tree.body:
        tgt = None
        if isinstance(n, ast.Assign) and len(n.targets) == 1:
            tgt = n.targets[0]
        elif isinstance(n, ast.AnnAssign):
            tgt = n.target
        if tgt is not None and getattr(tgt, "id", "") in (
                "DOMAIN_TERMS", "NO_ANSWER_MARKERS", "STOPWORD_CHARS"):
            found[tgt.id] = n.value
    assert isinstance(found.get("DOMAIN_TERMS"), ast.Dict), \
        "DOMAIN_TERMS 必须是字面量 dict（否则 gate05 静态审查失效）"
    assert isinstance(found.get("NO_ANSWER_MARKERS"), ast.Tuple), \
        "NO_ANSWER_MARKERS 必须是字面量 tuple"
    assert isinstance(found.get("STOPWORD_CHARS"), ast.Call), \
        "STOPWORD_CHARS 必须是 frozenset(...) 字面量调用"
