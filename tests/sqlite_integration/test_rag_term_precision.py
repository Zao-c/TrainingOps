# -*- coding: utf-8 -*-
"""GATE-05：检索相关性 / 术语精确匹配 / 保守拒答 的回归测试。

覆盖四类硬性要求（task-8）：
1. 领域词典只能收真实学科术语/型号，不得把评测题面口语硬编码成别名
   （评测泄漏清理，含 AST 静态断言）。
2. 专业术语（型号 / 报警号 / 缩写）必须能精确命中，不被口语成分稀释。
3. 保守拒答：库外实体 / 虚构报警码 -> 空表达式（0 命中）；真实 10036 等
   报警码与正常课程问题**不得**被误拒。
4. baseline_fts_query 与 build_fts_query 两个模式独立保留，接口 (expr, tokens)
   形状不变，且改进表达式绝不拼接 SQL / 授权片段。

纯函数 + 只读真实库；不连外部服务、不改实现文件、不引入模型。
"""
from __future__ import annotations

import ast
import os

import pytest

from src.library.search import _fts_query as lib_fts_query
from src.rag import retrieval as R


# ---------------------------------------------------------------- 1) 泄漏清理
#: 曾出现在 DOMAIN_TERMS 里的**评测题面口语**（必须全部消失）。
LEAKY_ALIASES = (
    "串进去的那个电阻", "串进去的电阻", "电阻要承担什么",
    "两阶段", "粗排完再上精排",
    "德国那家机器人厂", "三个字母缩写",
    "只能一个方向通电", "一个方向通电",
    "这玩意儿", "在解决啥问题",
    "打分式子", "不用调参",
    "类似 C 语言", "像不像 C",
)


def _all_aliases():
    out = []
    for _term, aliases in R.DOMAIN_TERMS.items():
        out.extend(aliases)
    return [a.lower() for a in out]


@pytest.mark.parametrize("leaky", LEAKY_ALIASES)
def test_no_eval_phrase_hardcoded_in_domain_terms(leaky):
    """评测题面口语绝不允许出现在领域词典里（否则等于背答案）。"""
    for alias in _all_aliases():
        assert leaky.lower() not in alias, (
            "领域词典仍含评测题面口语别名: %r" % leaky)


def test_domain_terms_only_real_terms():
    """领域词典必须全是真实学科术语/型号，且每个术语本身可解释。"""
    real_terms = {"IRB2600", "RobotStudio", "KUKA", "KRL", "IRC5",
                  "FlexPendant", "10036", "转数计数器", "ABB",
                  "基尔霍夫电流定律", "基尔霍夫电压定律", "二极管",
                  "单向导电性", "PN结", "LED", "限流电阻", "静态工作点",
                  "削顶失真", "单管放大电路", "整流", "滤波", "稳压",
                  "运算放大器", "TCP", "工件坐标系", "Smart组件",
                  "碰撞检测", "离线编程", "轨迹规划", "RAG", "RRF",
                  "混合检索", "Cross-Encoder", "重排序", "查询改写",
                  "Naive RAG", "Modular RAG"}
    assert set(R.DOMAIN_TERMS) == real_terms
    # 别名必须是术语本身或它的等价写法（英文缩写 / 中文全称），
    # 不得是「某个问句里的说法」——用通用口语特征判定，而不是猜长度。
    # 口语特征：疑问词 / 语气词 / 指代词 / 第一人称 / 口语连词。
    colloquial_markers = (
        "那家", "那个", "这个", "三个", "这玩意儿", "玩意儿",
        "咋", "呗", "啥", "嘛", "呃", "到底", "怎么", "为什么",
        "我还没", "搞懂", "大白话", "书上说", "老师", "我们",
        "行不行", "对不对", "是干嘛", "长啥样", "干嘛",
    )
    for term, aliases in R.DOMAIN_TERMS.items():
        for a in aliases:
            assert not any(m in a for m in colloquial_markers), (
                "领域词典含口语别名: %r -> %r" % (term, a))


def test_retrieval_source_has_no_evaluation_id_leak():
    """AST 静态断言：实现文件里不得出现 evaluation id（Q10/Q09…）。"""
    path = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))),
        "src", "rag", "retrieval.py")
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    tree = ast.parse(src)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            ds = ast.get_docstring(node, clean=False)
            if ds:
                docstrings.add(ds)
    # 代码与常量（去掉 docstring 后）不得含 Qdd 形式的评测 id
    code_only = src
    for ds in docstrings:
        code_only = code_only.replace(ds, "")
    import re
    assert not re.search(r"\bQ[0-9]{2}\b", code_only), \
        "retrieval.py 代码里出现评测 id"


# ---------------------------------------------------------------- 2) 术语精确匹配
@pytest.mark.parametrize("query,expected_token", [
    ("机器人报警 10036 怎么处理？", "10036"),
    ("IRB2600 工作站怎么搭？", "irb2600"),
    ("IRC5 控制柜面板", "irc5"),
    ("KUKA 的 KRL 语言", "krl"),
    ("RAG 的 RRF 融合策略", "rrf"),
    ("Cross-Encoder 精排", "cross-encoder"),
    ("9V 电源点亮 LED 串电阻", "9v"),
])
def test_professional_terms_are_matched_verbatim(query, expected_token):
    """型号 / 报警号 / 缩写必须以原样 token 进入表达式（精确匹配）。"""
    e, toks = R.build_fts_query(query)
    assert e != ""
    assert expected_token in e.lower(), (
        "术语未被精确匹配: %r not in %r" % (expected_token, e))
    assert expected_token in [t.lower() for t in toks]


def test_ascii_alarm_code_gets_its_own_or_branch():
    """ASCII/数字 token 必须能独立成支路（不依赖中文 bigram 稀释）。"""
    e, _ = R.build_fts_query("报警代码 10036 是什么意思")
    assert '"10036"' in e


def test_phrase_term_does_not_zero_out_recall():
    """短语（连续 bigram）只是加分项，不得因不连续出现就让整条查询归零。"""
    # 「限流电阻」在证据页正文里可能不连续出现
    e, _ = R.build_fts_query("限流电阻怎么算")
    assert e != ""
    assert " OR " in e  # 仍有 bigram OR 支路兜底


# ---------------------------------------------------------------- 3) 保守拒答
@pytest.mark.parametrize("q", [
    "设备报警代码 E1024 怎么处理？",
    "量子纠缠的贝尔不等式实验在哪一页？",
    "帮我查一下 ALM-9999 这个故障号的处理步骤？",
    "FANUC M-10iA 的轴数和负载参数是多少？",
])
def test_unanswerable_queries_abstain_with_empty_expression(q):
    e, toks = R.build_fts_query(q)
    assert (e, toks) == ("", [])
    assert R.explain(q)["will_abstain"] is True


@pytest.mark.parametrize("q", [
    "机器人报警 10036 转数计数器更新怎么处理？",
    "机器人系统弹出『转数计数器更新』那个提示，对应的报警号是多少？",
    "基尔霍夫电流定律怎么理解",
    "工件坐标系和工具坐标系有什么区别",
    "整流滤波稳压如何理解",
    "示教器是什么",
    "二极管为什么会单向导电",
])
def test_real_course_queries_are_not_falsely_abstained(q):
    """真实课程问题 / 真实报警码不得被误拒（拒答必须保守而不激进）。"""
    e, _ = R.build_fts_query(q)
    assert e != "", "误拒了真实课程问题: %r" % q
    assert R.explain(q)["will_abstain"] is False


def test_10036_alarm_never_abstains():
    """真实存在的 10036 报警码必须可检索（不得被 NO_ANSWER_MARKERS 误伤）。"""
    for q in ("10036 是什么报警", "10036 转数计数器更新",
              "转数计数器更新报警怎么处理"):
        e, _ = R.build_fts_query(q)
        assert e != ""
        assert R.explain(q)["will_abstain"] is False


def test_empty_and_pure_stopword_query_abstains():
    assert R.build_fts_query("") == ("", [])
    assert R.build_fts_query("    ") == ("", [])
    assert R.build_fts_query("怎么理解 讲讲呗 到底") == ("", [])


# ---------------------------------------------------------------- 4) 双模式独立
def test_two_modes_are_independent_and_not_merged():
    """baseline 与 improved 必须是两个独立函数，且 baseline 零改动。"""
    assert R.baseline_fts_query is not R.build_fts_query
    for q in ["设备报警代码 E1024 怎么处理？", "基尔霍夫电流定律怎么理解",
              "RAG 检索增强", "", "ABB IRC5", "10036 报警"]:
        assert R.baseline_fts_query(q) == lib_fts_query(q)
        assert R.build_fts_query(q) != R.baseline_fts_query(q) or q == ""


def test_interface_shape_is_stable():
    """(expr, tokens) 二元组形状不变，服务可直接消费。"""
    for q in ["IRB2600 工作站", "", "量子纠缠", "10036"]:
        e, t = R.build_fts_query(q)
        assert isinstance(e, str)
        assert isinstance(t, list)
        assert all(isinstance(x, str) for x in t)


def test_improved_expr_never_contains_sql_or_authz_fragments():
    """改进只改 MATCH 表达式，绝不拼接授权 / SQL 片段。"""
    for q in ["示教器急停", "IRC5 控制柜", "工件坐标系 TCP", "RAG RRF 混合检索"]:
        e, _ = R.build_fts_query(q)
        for forbidden in ("course_code", "doc_id", " and 0 ", "sensitive_status",
                          "select ", "union ", "internal", "material_scope"):
            assert forbidden not in e.lower()


def test_explain_surfaces_decision_factors():
    """explain() 必须给出可审计的决策依据（锚点/列/ASCII/是否拒答）。"""
    d = R.explain("机器人报警 10036 转数计数器更新怎么处理？")
    for key in ("query", "normalized_query", "anchors", "scored_columns",
                "ascii_tokens", "improved_expr", "improved_tokens",
                "baseline_tokens", "will_abstain", "no_answer_marker_hit"):
        assert key in d
    assert d["will_abstain"] is False
    assert "10036" in d["improved_expr"]


def test_explain_is_reproducible():
    q = "二极管为啥只能一个方向通电？"
    assert R.explain(q) == R.explain(q)


def test_normalize_keeps_subject_terms():
    """口语归一只能删语气/疑问框架，不得删掉实词术语。"""
    n = R.normalize_query("基尔霍夫电流定律到底该怎么理解，能别背公式吗？")
    assert "基尔霍夫电流定律" in n
    assert "怎么理解" not in n
    assert "别背公式" not in n


# ---------------------------------------------------------------- 真实库（可跳过）
def test_real_library_term_precision_trace():
    """真实库 trace：术语查询必须真的命中含该术语的 chunk（可回查）。

    只读 assets/real/library.db；库不存在时 skip（不伪造结论）。
    """
    from src.rag.eval import runner
    if not os.path.exists(runner.DEFAULT_DB):
        pytest.skip("real library.db not available")
    from src.rag.library_service import _scoped_sql, AUTHORIZED_ROOTS
    import sqlite3
    grants = runner.read_grants(runner.DEFAULT_DB)
    scope = runner.build_scope(grants, ["C1-SYN"])
    sql, sp = _scoped_sql(scope)
    con = sqlite3.connect("file:" + runner.DEFAULT_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        e, _ = R.build_fts_query("转数计数器更新报警 10036")
        rows = con.execute(sql, [e, *AUTHORIZED_ROOTS, *sp, 5]).fetchall()
        assert rows, "10036 相关查询在真实库应至少命中 1 条"
        joined = " ".join((r["heading"] or "") + (r["body_text"] or "")
                          for r in rows)
        assert "10036" in joined or "转数" in joined
    finally:
        con.close()
