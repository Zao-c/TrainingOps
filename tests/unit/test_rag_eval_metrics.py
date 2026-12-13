# -*- coding: utf-8 -*-
"""src/rag/eval/metrics.py 单元测试（纯函数，不连库、不依赖外部服务）。

覆盖：Recall@K / Precision@K / MRR / 无关引用率 / 跨课程错误引用 /
无答案拒答 / 聚合延迟与失败计数 / 非法标签防御。
"""
from __future__ import annotations

import pytest

from src.rag.eval import metrics


def _c(cid, course="ELEC"):
    return {"chunk_id": cid, "course_code": course}


def _sample(relevance="positive", expected=("A", "B"), course="ELEC",
            identity=("C1-SYN",), sid="S1"):
    return {"id": sid, "query": "q", "course_code": course,
            "identity": list(identity), "expected_evidence": list(expected),
            "relevance": relevance, "category": "elec_term", "split": "dev"}


# ---------------------------------------------------------------- Recall/Precision/MRR
def test_recall_precision_full_hit():
    exp = ["A", "B"]
    ret = [_c("A"), _c("B"), _c("X")]
    assert metrics.recall_at_k(exp, ret, 3) == pytest.approx(2 / 2)
    assert metrics.precision_at_k(exp, ret, 3) == pytest.approx(2 / 3)
    # 固定分母 K，不是返回条数
    assert metrics.precision_at_k(exp, ret[:2], 5) == pytest.approx(2 / 5)


def test_recall_partial_and_k_cut():
    exp = ["A", "B", "C"]
    ret = [_c("A"), _c("Z"), _c("B"), _c("C")]
    assert metrics.recall_at_k(exp, ret, 2) == pytest.approx(1 / 3)
    assert metrics.recall_at_k(exp, ret, 5) == pytest.approx(3 / 3)


def test_mrr_first_rank_and_none():
    assert metrics.reciprocal_rank(["A", "B"], [_c("X"), _c("A")], 5)         == pytest.approx(0.5)
    assert metrics.reciprocal_rank(["A"], [_c("X"), _c("Y")], 5) == 0.0
    assert metrics.reciprocal_rank([], [_c("A")], 5) == 0.0
    # K 之外的命中不计
    assert metrics.reciprocal_rank(["A"], [_c("X"), _c("Y"), _c("A")], 2) == 0.0


# ---------------------------------------------------------------- 无关引用率
def test_irrelevant_count_positive_vs_no_answer():
    ret = [_c("A"), _c("X"), _c("Y")]
    assert metrics.irrelevant_count("positive", ["A"], ret, 3) == 2
    # 负例/无答案：返回任何引用都算无关（正确行为是拒答）
    assert metrics.irrelevant_count("negative", [], ret, 3) == 3
    assert metrics.irrelevant_count("unanswerable", [], [], 3) == 0


# ---------------------------------------------------------------- 跨课程（按 course_code）
def test_cross_course_counts_hard_vs_soft():
    # C1-SYN 被授权 ELEC / RAG-V1；样本声明 ELEC
    ret = [_c("A", "ELEC"), _c("B", "RAG-V1"), _c("C", "ROB-OP")]
    out = metrics.cross_course_counts("ELEC", ["ELEC", "RAG-V1"], ret, 3)
    assert out["cross_course_error_citations"] == 1   # ROB-OP 越权（硬错误）
    assert out["course_mismatch_citations"] == 2      # RAG-V1 + ROB-OP 串课（软噪声）


def test_cross_course_error_zero_when_scope_exact():
    ret = [_c("A", "ELEC"), _c("B", "ELEC")]
    out = metrics.cross_course_counts("ELEC", ["ELEC"], ret, 2)
    assert out["cross_course_error_citations"] == 0
    assert out["course_mismatch_citations"] == 0


# ---------------------------------------------------------------- evaluate_sample
def test_evaluate_sample_positive_failure_on_low_recall():
    s = _sample()
    row = metrics.evaluate_sample(s, [_c("X"), _c("Y")], 5, ["ELEC"], 1.5)
    assert row["recall_at_k"] == 0.0
    assert row["irrelevant_citations"] == 2
    assert row["is_failure"] is True
    assert any("recall" in r for r in row["failure_reasons"])


def test_evaluate_sample_positive_full_recall_not_failure():
    s = _sample(expected=["A", "B"])
    row = metrics.evaluate_sample(s, [_c("A"), _c("B")], 5, ["ELEC"])
    assert row["recall_at_k"] == 1.0
    assert row["reciprocal_rank"] == 1.0
    assert row["is_failure"] is False
    assert row["abstain_correct"] is None     # positive 无拒答概念


def test_evaluate_sample_unanswerable_abstain_is_correct():
    s = _sample(relevance="unanswerable", expected=[])
    ok = metrics.evaluate_sample(s, [], 5, ["ELEC"])
    assert ok["abstain_correct"] is True
    assert ok["false_citation"] is False
    assert ok["is_failure"] is False
    bad = metrics.evaluate_sample(s, [_c("A")], 5, ["ELEC"])
    assert bad["false_citation"] is True
    assert bad["is_failure"] is True


def test_evaluate_sample_negative_false_citation_is_failure():
    s = _sample(relevance="negative", expected=[])
    row = metrics.evaluate_sample(s, [_c("A", "ROB-OP")], 5,
                                  ["ELEC"])  # ROB-OP 不在授权内
    assert row["cross_course_error_citations"] == 1
    assert row["false_citation"] is True
    assert row["is_failure"] is True


def test_evaluate_sample_rejects_bad_labels():
    with pytest.raises(ValueError):
        metrics.evaluate_sample(_sample(relevance="weird"), [], 5, ["ELEC"])
    with pytest.raises(ValueError):
        metrics.evaluate_sample(_sample(relevance="positive", expected=[]),
                                [], 5, ["ELEC"])
    with pytest.raises(ValueError):
        metrics.evaluate_sample(_sample(relevance="unanswerable",
                                        expected=["A"]), [], 5, ["ELEC"])


# ---------------------------------------------------------------- aggregate
def test_aggregate_mixed_batch():
    rows = [
        metrics.evaluate_sample(_sample(sid="P1", expected=["A"]),
                                [_c("A")], 5, ["ELEC"], 10.0),
        metrics.evaluate_sample(_sample(sid="P2", expected=["A", "B"]),
                                [_c("X"), _c("A")], 5, ["ELEC"], 20.0),
        metrics.evaluate_sample(_sample(sid="N1", relevance="unanswerable",
                                        expected=[]), [], 5, ["ELEC"], 30.0),
        metrics.evaluate_sample(_sample(sid="N2", relevance="negative",
                                        expected=[]), [_c("Z")], 5,
                                ["ELEC"], 40.0),
    ]
    agg = metrics.aggregate(rows, 5)
    assert agg["n_samples"] == 4
    assert agg["n_positive"] == 2
    assert agg["recall_at_k_mean"] == pytest.approx((1.0 + 0.5) / 2)
    assert agg["precision_at_k_mean"] == pytest.approx((0.2 + 0.2) / 2)
    assert agg["mrr"] == pytest.approx((1.0 + 0.5) / 2)
    assert agg["positive_full_recall_rate"] == pytest.approx(0.5)
    # 4 条返回中：P1 全相关(0)、P2 1 条无关、N2 1 条无关 = 2/4
    assert agg["total_returned_citations"] == 4
    assert agg["total_irrelevant_citations"] == 2
    assert agg["irrelevant_citation_rate_micro"] == pytest.approx(0.5)
    assert agg["abstain_accuracy_on_no_answer"] == pytest.approx(0.5)
    assert agg["false_citation_rate_on_no_answer"] == pytest.approx(0.5)
    assert agg["cross_course_error_citations_total"] == 0
    assert agg["latency_ms_mean"] == pytest.approx(25.0)
    assert agg["latency_ms_max"] == pytest.approx(40.0)
    assert agg["latency_ms_p50"] == pytest.approx(25.0)
    # 失败样本：P2 低召回 + N2 误引用 = 2；N1 正确拒答不算失败，P1 全召回不算失败
    assert agg["n_failures"] == 2
    assert [r["id"] for r in rows if r["is_failure"]] == ["P2", "N2"]


def test_aggregate_empty():
    agg = metrics.aggregate([], 5)
    assert agg["n_samples"] == 0
    assert agg["recall_at_k_mean"] == 0.0
    assert agg["latency_ms_p95"] == 0.0


def test_percentile_interpolation_via_aggregate():
    rows = [metrics.evaluate_sample(_sample(sid="P%d" % i, expected=["A"]),
                                    [_c("A")], 5, ["ELEC"], float(v))
            for i, v in enumerate([1, 2, 3, 4, 100])]
    agg = metrics.aggregate(rows, 5)
    assert agg["latency_ms_p50"] == pytest.approx(3.0)
    assert agg["latency_ms_p95"] == pytest.approx(80.8)
