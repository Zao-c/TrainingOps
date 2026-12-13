"""RAG 检索质量指标（纯函数，可独立单测）。

口径（写在前面，便于 C / Lead 独立复核）
--------------------------------------
输入是一条评测样本 + 该次检索返回的 citations（有序）+ K + 授权课程集合。
citation 只需提供 chunk_id / course_code 两个字段（dict 或对象均可）。

1) Recall@K / Precision@K / MRR 只在 relevance="positive" 样本上计算：
   负例与无答案样本没有 expected_evidence，Recall 无定义，强行算 0 会
   把「正确拒答」误记成失败。
   * relevant(c) = c.chunk_id in expected_evidence
   * Recall@K    = |{前 K 条中的相关引用}| / |expected_evidence|
   * Precision@K = |{前 K 条中的相关引用}| / K          （固定分母 K）
   * MRR         = 1 / (第一条相关引用的排名)，K 内无相关则 0
2) 无关引用率（irrelevant_citation_rate）：
   * 对 positive：前 K 条里不在 expected_evidence 的引用 = 无关引用；
   * 对 negative / unanswerable：**任何**返回的引用都是无关引用
     （正确答案就是「没有授权依据，不虚构来源」）；
   * micro = 总无关引用数 / 总返回引用数；macro = 各样本比率的均值。
3) 跨课程错误引用（按 course_code 判定，任务硬性要求）：
   * cross_course_error_citations：citation.course_code 不在
     allowed_course_codes（该 identity 的课程授权集合，含共享文档的
     course_code）内的引用数 —— 这是**授权级硬错误**，理想恒为 0；
     它由 RealLibraryRAGService 的 scope_conditions 下推 SQL 保证，
     因此该指标同时是「授权零回归」的护栏。
   * course_mismatch_citations：citation.course_code != sample.course_code
     的引用数 —— 软噪声（同一 identity 也可能被授权多门课，检索串到
     别的课仍算相关性噪声，但不算越权）。
4) 无答案/负例拒答：
   * abstain_correct = 该样本 citations 为空（resolved=False）。
   * false_citation = 有任意返回（OR-of-bigrams 太宽时的典型失败）。
5) 延迟：runner 用 time.perf_counter 包住整次 service.search() 实测，
   本模块只负责聚合 p50/p95/mean/max，不自己计时、不造数。

所有函数都是纯函数：不读文件、不连库、不 import 任何业务模块。
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Sequence

POSITIVE = "positive"
NEGATIVE = "negative"
UNANSWERABLE = "unanswerable"
VALID_RELEVANCE = (POSITIVE, NEGATIVE, UNANSWERABLE)
NO_ANSWER_LABELS = (NEGATIVE, UNANSWERABLE)


def _field(c: Any, name: str) -> Any:
    """citation 既可能是 dict（RAG 服务返回 plain dict）也可能是对象。"""
    if isinstance(c, Mapping):
        return c.get(name)
    return getattr(c, name, None)


def _ids(citations: Sequence[Any], k: int) -> List[str]:
    return [str(_field(c, "chunk_id")) for c in citations[:k]]


def _courses(citations: Sequence[Any], k: int) -> List[str]:
    return [str(_field(c, "course_code") or "") for c in citations[:k]]


def recall_at_k(expected: Iterable[str], retrieved: Sequence[Any],
                k: int) -> float:
    """Recall@K = 命中的期望证据数 / 期望证据总数；expected 为空返回 0.0。"""
    exp = {str(x) for x in expected}
    if not exp:
        return 0.0
    hits = sum(1 for cid in _ids(retrieved, k) if cid in exp)
    return hits / len(exp)


def precision_at_k(expected: Iterable[str], retrieved: Sequence[Any],
                   k: int) -> float:
    """Precision@K = 命中数 / K（固定分母，不因返回少而虚高）。"""
    if k <= 0:
        return 0.0
    exp = {str(x) for x in expected}
    hits = sum(1 for cid in _ids(retrieved, k) if cid in exp)
    return hits / k


def reciprocal_rank(expected: Iterable[str], retrieved: Sequence[Any],
                    k: int) -> float:
    """MRR（单样本即 RR）：第一条相关引用排名的倒数；无命中为 0.0。"""
    exp = {str(x) for x in expected}
    if not exp:
        return 0.0
    for rank, cid in enumerate(_ids(retrieved, k), start=1):
        if cid in exp:
            return 1.0 / rank
    return 0.0


def irrelevant_count(relevance: str, expected: Iterable[str],
                     retrieved: Sequence[Any], k: int) -> int:
    """前 K 条里「无关引用」的条数。

    positive      -> 不在 expected_evidence 里的都算无关；
    negative / unanswerable -> 返回的全部都算无关（正确行为是拒答）。
    """
    top = list(retrieved[:k])
    if relevance in NO_ANSWER_LABELS:
        return len(top)
    exp = {str(x) for x in expected}
    return sum(1 for c in top if str(_field(c, "chunk_id")) not in exp)


def cross_course_counts(sample_course: str, allowed_courses: Iterable[str],
                        retrieved: Sequence[Any], k: int) -> Dict[str, int]:
    """按 course_code 统计两类跨课程引用。

    Returns
      {"cross_course_error_citations": int, "course_mismatch_citations": int}
    """
    allowed = {str(x) for x in allowed_courses if str(x)}
    declared = str(sample_course or "")
    courses = _courses(retrieved, k)
    hard = sum(1 for cc in courses if cc not in allowed)
    soft = sum(1 for cc in courses if cc != declared)
    return {
        "cross_course_error_citations": hard,
        "course_mismatch_citations": soft,
    }


def evaluate_sample(sample: Mapping[str, Any], citations: Sequence[Any],
                    k: int, allowed_courses: Iterable[str],
                    latency_ms: float = 0.0) -> Dict[str, Any]:
    """单样本指标 + 判定，runner 与单测共用同一个函数。"""
    relevance = str(sample["relevance"])
    if relevance not in VALID_RELEVANCE:
        raise ValueError("unknown relevance: %r" % relevance)
    expected = [str(x) for x in (sample.get("expected_evidence") or [])]
    if relevance == POSITIVE and not expected:
        raise ValueError("positive sample must have expected_evidence")
    if relevance in NO_ANSWER_LABELS and expected:
        raise ValueError("negative/unanswerable sample must have empty expected_evidence")

    top = list(citations[:k])
    retrieved_ids = _ids(citations, k)
    courses = _courses(citations, k)
    irr = irrelevant_count(relevance, expected, citations, k)
    cc = cross_course_counts(sample.get("course_code", ""), allowed_courses,
                             citations, k)

    rec = recall_at_k(expected, citations, k) if relevance == POSITIVE else None
    prec = precision_at_k(expected, citations, k) if relevance == POSITIVE else None
    rr = reciprocal_rank(expected, citations, k) if relevance == POSITIVE else None
    abstain = (len(top) == 0)

    # 失败判定（写清楚理由，避免"看着像通过"）
    reasons: List[str] = []
    if relevance == POSITIVE:
        if rec is not None and rec < 1.0:
            reasons.append("recall_at_k<1.0 (%.3f)" % rec)
        if abstain:
            reasons.append("positive sample abstained (no evidence)")
    else:
        if not abstain:
            reasons.append("should_abstain_but_returned_%d_citations" % len(top))
    if cc["cross_course_error_citations"] > 0:
        reasons.append("cross_course_error_citations=%d"
                       % cc["cross_course_error_citations"])

    return {
        "id": sample["id"],
        "query": sample["query"],
        "relevance": relevance,
        "category": sample.get("category", ""),
        "split": sample.get("split", ""),
        "course_code": sample.get("course_code", ""),
        "identity": list(sample.get("identity") or []),
        "expected_evidence": expected,
        "retrieved_ids": retrieved_ids,
        "retrieved_courses": courses,
        "n_retrieved": len(top),
        "relevant_hits": (len(top) - irr) if relevance == POSITIVE else 0,
        "irrelevant_citations": irr,
        "irrelevant_rate": (irr / len(top)) if top else 0.0,
        "recall_at_k": rec,
        "precision_at_k": prec,
        "reciprocal_rank": rr,
        "abstain_correct": abstain if relevance in NO_ANSWER_LABELS else None,
        "false_citation": (not abstain) if relevance in NO_ANSWER_LABELS else None,
        "cross_course_error_citations": cc["cross_course_error_citations"],
        "course_mismatch_citations": cc["course_mismatch_citations"],
        "latency_ms": float(latency_ms),
        "is_failure": bool(reasons),
        "failure_reasons": reasons,
    }


def _mean(values: Sequence[float]) -> float:
    return (sum(values) / len(values)) if values else 0.0


def _percentile(values: Sequence[float], p: float) -> float:
    """线性插值百分位；空列表返回 0.0。纯函数，无 numpy 依赖。"""
    if not values:
        return 0.0
    xs = sorted(float(v) for v in values)
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * p
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return xs[lo] * (1 - frac) + xs[hi] * frac


def aggregate(per_sample: Sequence[Mapping[str, Any]], k: int) -> Dict[str, Any]:
    """把逐样本指标聚合成一次评测的总体指标（真实 stdout 直接打印这个）。"""
    rows = list(per_sample)
    pos = [r for r in rows if r["relevance"] == POSITIVE]
    noans = [r for r in rows if r["relevance"] in NO_ANSWER_LABELS]

    total_returned = sum(int(r["n_retrieved"]) for r in rows)
    total_irrelevant = sum(int(r["irrelevant_citations"]) for r in rows)

    lat = [float(r["latency_ms"]) for r in rows]
    return {
        "k": k,
        "n_samples": len(rows),
        "n_positive": len(pos),
        "n_negative": sum(1 for r in rows if r["relevance"] == NEGATIVE),
        "n_unanswerable": sum(1 for r in rows if r["relevance"] == UNANSWERABLE),
        # 相关性指标（仅 positive 有定义）
        "recall_at_k_mean": _mean([r["recall_at_k"] for r in pos]),
        "precision_at_k_mean": _mean([r["precision_at_k"] for r in pos]),
        "mrr": _mean([r["reciprocal_rank"] for r in pos]),
        "positive_full_recall_rate": _mean(
            [1.0 if r["recall_at_k"] is not None and r["recall_at_k"] >= 1.0 else 0.0
             for r in pos]),
        # 无关引用率
        "irrelevant_citation_rate_micro": (
            total_irrelevant / total_returned if total_returned else 0.0),
        "irrelevant_citation_rate_macro": _mean(
            [r["irrelevant_rate"] for r in rows]),
        "total_returned_citations": total_returned,
        "total_irrelevant_citations": total_irrelevant,
        # 跨课程（按 course_code 判定）
        "cross_course_error_citations_total": sum(
            int(r["cross_course_error_citations"]) for r in rows),
        "course_mismatch_citations_total": sum(
            int(r["course_mismatch_citations"]) for r in rows),
        "samples_with_cross_course_error": sum(
            1 for r in rows if r["cross_course_error_citations"] > 0),
        # 无答案 / 负例拒答
        "abstain_accuracy_on_no_answer": _mean(
            [1.0 if r["abstain_correct"] else 0.0 for r in noans]),
        "false_citation_rate_on_no_answer": _mean(
            [1.0 if r["false_citation"] else 0.0 for r in noans]),
        "no_answer_samples": len(noans),
        # 延迟（runner 实测值）
        "latency_ms_mean": _mean(lat),
        "latency_ms_p50": _percentile(lat, 0.50),
        "latency_ms_p95": _percentile(lat, 0.95),
        "latency_ms_max": max(lat) if lat else 0.0,
        # 失败样本
        "n_failures": sum(1 for r in rows if r["is_failure"]),
    }


__all__ = [
    "POSITIVE", "NEGATIVE", "UNANSWERABLE", "VALID_RELEVANCE",
    "NO_ANSWER_LABELS", "recall_at_k", "precision_at_k",
    "reciprocal_rank", "irrelevant_count", "cross_course_counts",
    "evaluate_sample", "aggregate",
]
