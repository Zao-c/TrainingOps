# -*- coding: utf-8 -*-
"""src/rag/retrieval.py 单元测试 + baseline/improved A/B 契约测试。

纯函数 / 只读真实库；不连外部服务、不改任何实现文件、不引入模型。
锁住：可解释查询处理、停用词归一、领域锚点、短语构造、无答案拒答、
baseline 对照函数字节级一致、improved 不伪造授权条件。
"""
from __future__ import annotations

import pytest

from src.library.search import _fts_query as lib_fts_query
from src.rag import retrieval as R


# ---------------------------------------------------------------- baseline 对照
def test_baseline_is_exactly_library_fts_query():
    qs = ["设备报警代码 E1024 怎么处理？", "基尔霍夫电流定律怎么理解",
          "RAG 检索增强", "", "ABB IRC5"]
    for q in qs:
        assert R.baseline_fts_query(q) == lib_fts_query(q)
        e, t = R.baseline_fts_query(q)
        assert isinstance(e, str) and isinstance(t, list)


def test_build_fts_query_returns_same_shape():
    e, t = R.build_fts_query("基尔霍夫电流定律怎么理解")
    assert isinstance(e, str) and isinstance(t, list)


# ---------------------------------------------------------------- 停用词 / 归一
def test_normalize_removes_colloquial_templates():
    q = "基尔霍夫电流定律到底该怎么理解，能别背公式吗？"
    n = R.normalize_query(q)
    assert "怎么理解" not in n
    assert "别背公式" not in n
    assert "基尔霍夫电流定律" in n


def test_stopword_chars_are_dropped_from_bigrams():
    q = "量子纠缠的贝尔不等式实验在本课程哪一页讲的？"
    e = R.explain(q)
    # 通用疑问框架 bigram 不进 OR 组
    assert "本课" not in e["improved_expr"]
    assert "页讲" not in e["improved_expr"]
    assert "讲的" not in e["improved_expr"]


# ---------------------------------------------------------------- 领域锚点 / 短语
def test_find_anchors_does_not_map_colloquial_eval_phrases():
    """GATE-05：领域词典只收真实术语/型号，不得把评测题面口语查表映射。

    这两组断言一正一反，比旧断言更强：
    * 反向：题面口语（德国那家机器人厂 / 三个字母缩写）**不得**被映射成
      KUKA / KRL——否则等于把评测问句的答案写进实现，对未见过的新问法
      完全不泛化。
    * 正向：真实术语/型号仍必须能被识别，保证专业术语精确匹配不退步。
    """
    a = R.find_anchors("德国那家机器人厂的编程语言，书上说的三个字母缩写是啥？")
    assert "KUKA" not in a and "KRL" not in a

    b = R.find_anchors("老师，第二步那个『工件坐标系』我还没搞懂")
    assert "工件坐标系" in b

    # 正向：真实学科术语 / 型号 / 缩写仍可识别
    for q, expect in [
        ("KUKA 的编程语言 KRL 是什么", {"KUKA", "KRL"}),
        ("IRB2600 工作站怎么搭", {"IRB2600"}),
        ("混合检索里 RRF 融合策略", {"混合检索", "RRF"}),
        ("Cross-Encoder 精排怎么做", {"Cross-Encoder"}),
        ("基尔霍夫电流定律 KCL 是什么", {"基尔霍夫电流定律"}),
    ]:
        got = set(R.find_anchors(q))
        assert expect & got, "真实术语未被识别: %r -> %r" % (q, got)


def test_term_to_phrase_is_continuous_bigram_sequence():
    p = R.term_to_phrase("基尔霍夫电流定律")
    assert p.startswith('"') and p.endswith('"')
    assert "基尔 尔霍 霍夫 夫电 电流 流定 定律" in p
    # ASCII 单术语退化为单 token
    assert '"krl"' in R.term_to_phrase("KRL")


def test_multi_anchor_terms_are_all_kept_and_narrowed():
    """GATE-05：多锚点必须都进入表达式，但**不得**用 AND 强制共现。

    实测反例：两个真实锚点（如「转数计数器」+ 报警号）AND 共现时，只含
    其中一个锚点的正确证据页会被整条排除（Q04 4/4 -> 0）。因此这里断言：
      * 两个真实术语都出现在表达式中（不丢锚点）；
      * 表达式比 baseline 的 OR-of-bigrams 更窄（有收窄，不退化成任意词）；
      * 不引入 AND 硬约束（否则会整条丢失召回）。
    """
    q = "混合检索里 RRF 融合策略怎么用"
    e, _ = R.build_fts_query(q)
    assert "混合" in e and "rrf" in e
    assert " AND " not in e          # 不做 AND 强约束（会整条丢召回）
    assert e.count(" OR ") < lib_fts_query(q)[0].count(" OR ")

    # Cross-Encoder 精排同理：真实术语保留 + OR 收窄
    q2 = "Cross-Encoder 精排怎么做"
    e2, _ = R.build_fts_query(q2)
    assert "cross-encoder" in e2.lower()
    assert " AND " not in e2


def test_quality_score_rejects_stopword_and_single_char():
    assert R.quality_score("怎么", "") == 0.0
    assert R.quality_score("么处", "") == 0.0
    assert R.quality_score("的编", "") == 0.0
    assert R.quality_score("基", "") == 0.0
    assert R.quality_score("基尔", "") >= 1.0
    assert R.quality_score("e1024", "") >= 1.2


# ---------------------------------------------------------------- 无答案拒答（硬约束）
@pytest.mark.parametrize("q", [
    "设备报警代码 E1024 怎么处理？",
    "量子纠缠的贝尔不等式实验在本课程哪一页讲的？",
    "帮我查一下 ALM-9999 这个故障号的处理步骤？",
])
def test_unanswerable_queries_abstain(q):
    e, t = R.build_fts_query(q)
    assert e == "" and t == []
    assert R.explain(q)["will_abstain"] is True


def test_real_10036_alarm_does_not_abstain():
    """真实报警码 10036 不得被误拒——但只能靠通用机制，不能靠查表别名。

    两类断言：
      * 原句**显式**含 10036 时，ASCII/数字 token 必须作为独立支路进入表达式
        （通用抽取，不是查表）。
      * 原句不含 10036 字样、但含真实术语「转数计数器」时，必须不拒答
        （10036 的正文行由该术语召回），且不得因 NO_ANSWER_MARKERS 误判。
    """
    q = "机器人报警 10036 转数计数器更新怎么处理？"
    e, _ = R.build_fts_query(q)
    assert e != ""
    assert "10036" in e
    assert R.explain(q)["will_abstain"] is False

    # 原句无 10036 字样：仍不得拒答（真实术语仍能召回该报警行）
    q2 = "机器人系统弹出『转数计数器更新』那个提示，对应的报警号是多少？"
    e2, _ = R.build_fts_query(q2)
    assert e2 != ""
    assert R.explain(q2)["will_abstain"] is False


def test_empty_query_abstains():
    assert R.build_fts_query("") == ("", [])
    assert R.build_fts_query("怎么理解 讲讲呗 到底") == ("", [])


# ---------------------------------------------------------------- 授权 / 来源不牺牲
def test_improved_expr_never_contains_sql_or_scope_tokens():
    """改进只改 MATCH 表达式，绝不拼接授权/SQL 片段。"""
    for q in ["示教器急停", "IRC5 控制柜", "工件坐标系 TCP", "RAG RRF 混合检索"]:
        e, _ = R.build_fts_query(q)
        for forbidden in ("course_code", "doc_id", " and 0 ", "sensitive_status",
                          "select ", "union ", "internal"):
            assert forbidden not in e.lower()


def test_explain_is_pure_and_reproducible():
    q = "二极管为啥只能一个方向通电？"
    assert R.explain(q) == R.explain(q)
    d = R.explain(q)
    assert d["baseline_or_terms"] >= d["improved_or_terms"]


# ---------------------------------------------------------------- A/B 契约（真实库，只读）
def test_ab_same_dataset_same_runner(tmp_path=None):
    """同一 runner/同一 K 下跑两个模式，结果结构可比、authorization 不被放宽。"""
    from src.rag.eval import runner
    if not __import__("os").path.exists(runner.DEFAULT_DB):
        pytest.skip("real library.db not available")
    samples = runner.load_dataset()
    assert len(samples) == 24
    b = runner.run_evaluation("baseline", k=5, samples=samples)
    i = runner.run_evaluation("improved", k=5, samples=samples)
    assert b["k"] == i["k"] == 5
    assert len(b["per_sample"]) == len(i["per_sample"]) == 24
    # 授权零回归：两个模式都不得出现越权 course_code 引用
    assert b["metrics"]["cross_course_error_citations_total"] == 0
    assert i["metrics"]["cross_course_error_citations_total"] == 0
    # 无答案拒答能力不得下降
    assert i["metrics"]["abstain_accuracy_on_no_answer"] >=            b["metrics"]["abstain_accuracy_on_no_answer"]
    # 不能以「多召回」冒充提升：improved 返回引用总数不得更多
    assert i["metrics"]["total_returned_citations"] <=            b["metrics"]["total_returned_citations"]
