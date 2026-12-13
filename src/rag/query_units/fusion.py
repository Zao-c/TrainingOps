# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：多路召回融合 + 同页去重（从 retrieval.py 原样平移）。

这一层只处理「**已经过 SQL 授权 + SAFE/indexed 过滤**的候选行」：

* 绝不重新拼 SQL、绝不放宽 scope_conditions、绝不伪造 doc_id/chunk_id；
* 去重保留的那一条始终是真实库行的 doc_id/unit_index/heading/body，
  chunk_id 仍为 REAL-<doc_id>-<unit_index>，可逐条回查；
* 「不同课程相似文档绝不合并权限」：内容合并键包含 course_code。

RRF 的取值依据（真实对照实验，不是偏好）
----------------------------------------
dev 集 n=30：union_bm25 Recall=0.0000/MRR=0.0000/fails=28；
             rrf        Recall=0.4375/MRR=0.3694/fails=21。
根因：两路 MATCH 的 bm25 分数量纲不可比，绝对分数并集会被「少词路」噪声行
占据；RRF 用各路**名次**融合，与量纲无关。因此默认 fusion = RRF，
但 union_bm25 仍保留为可选的 A/B 退化对照。

排序稳定性
----------
最终排序键是 (-fusion_score, doc_id, unit_index)。第三/四分量是在分数完全
相同时的确定性打破平局，保证同一批候选每次排出完全相同的顺序——
这是"结果可复现"的硬要求，平移时不得删改。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Sequence, Tuple

from src.rag.query_units.query_norm import ASCII_WORD

#: 两路召回的路线名（仅用于可解释观测，不参与放行判断）。
ROUTE_BASELINE = "baseline_or"
ROUTE_IMPROVED = "improved_terms"

#: 融合策略（由对照实验决定默认，见 reports/phase-04/b-multipath-fusion-ab.md）。
FUSION_UNION_BM25 = "union_bm25"
FUSION_RRF = "rrf"
VALID_FUSIONS = (FUSION_UNION_BM25, FUSION_RRF)
DEFAULT_FUSION = FUSION_RRF
RRF_K = 60

#: 精确匹配优先级：仅在「真实 ASCII 型号/报警号」完整命中时给一个小幅、
#: 可解释的排序加成（不改变 bm25 的相对量级，不把无关行抬过相关行）。
#: 教训（rr06 真实 stdout）：曾把加成设为 1000 且对任意术语子串命中，
#: 结果任何含 "led" 的页都被抬到 top-1，把 9V 证据页与 10036 报警页挤出
#: 结果。精确匹配优先 ≠ 压倒性重排，只能是同层级内的微弱优先。
EXACT_MATCH_BONUS_RANK = 0.5


def content_key(hit: Dict[str, Any]) -> Tuple[str, str, str]:
    """内容副本合并键 = (course_code, 归一化 heading, 归一化 body)。

    * course_code 必须参与：不同课程相似文档**绝不合并权限**。
    * 归一化只做空白折叠 + 小写，不改字（保留真实文本，可复核）。
    """
    cc = str(hit.get("course_code") or "")
    h = re.sub(r"\s+", " ", str(hit.get("heading") or "")).strip().lower()
    b = re.sub(r"\s+", " ", str(hit.get("body_text") or "")).strip().lower()
    return cc, h, b


def bm25(hit: Dict[str, Any]) -> float:
    """bm25(assets_fts) 为负数，越接近 0 越相关；缺失按 -inf 处理。"""
    v = hit.get("rank")
    if v is None:
        return float("-inf")
    try:
        return float(v)
    except (TypeError, ValueError):
        return float("-inf")


def rrf_score(ranks: Sequence[int], k: int = RRF_K) -> float:
    """标准 RRF：score(d) = Σ 1/(k + rank_i(d))，rank 从 1 开始。"""
    return sum(1.0 / (k + r) for r in ranks)


def dedupe_candidates(hits: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """两级去重：同页只占一个名额；同课程同文副本合并为一个代表。

    规则（顺序固定、可解释）
      1) 同 (doc_id, unit_index) 只保留 bm25 最高的一条（同一个 chunk 不占位两次）。
      2) 同 (course_code, heading, body) 的多份导出副本合并：
         保留 bm25 最高那条**真实** doc_id/unit_index/course_code/heading/body，
         其余记为 duplicates（含各自真实 doc_id/unit_index），供报告逐条列出。
      3) 不同 course_code 即使文本完全相同也**不合并**（权限隔离）。
      4) 空 heading+body 的行不做内容合并（避免把无关空页粘在一起），
         只走第 1 级同页去重。

    返回 {"representatives": [...], "duplicates": [...],
          "by_chunk_dropped": n1, "by_content_merged": n2}
    representatives 按输入顺序（调用方已按融合分数排好）保持，不重新排序。
    """
    by_chunk: Dict[Tuple[str, int], Dict[str, Any]] = {}
    chunk_dropped = 0
    for h in hits:
        key = (str(h.get("doc_id") or ""), int(h.get("unit_index") or 0))
        cur = by_chunk.get(key)
        if cur is None or bm25(h) > bm25(cur):
            if cur is not None:
                chunk_dropped += 1
            by_chunk[key] = dict(h)

    reps: List[Dict[str, Any]] = []
    dup_groups: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for h in by_chunk.values():
        cc, hd, bd = content_key(h)
        if not hd and not bd:
            # 空内容：不合并，直接作为独立代表（仍带观测字段）
            single = dict(h)
            single["equivalent_doc_ids"] = [single.get("doc_id")]
            single["merged_from_count"] = 1
            reps.append(single)
            continue
        key = (cc, hd, bd)
        cur = dup_groups.get(key)
        if cur is None:
            rep = dict(h)
            rep["equivalent_doc_ids"] = [rep.get("doc_id")]
            rep["merged_from_count"] = 1
            dup_groups[key] = {"representative": rep, "duplicates": []}
            reps.append(dup_groups[key]["representative"])
        else:
            cur["duplicates"].append({
                "chunk_id": h.get("chunk_id"),
                "doc_id": h.get("doc_id"),
                "unit_index": h.get("unit_index"),
                "course_code": h.get("course_code"),
                "rank": h.get("rank"),
            })
            rep = cur["representative"]
            did = h.get("doc_id")
            if did not in rep["equivalent_doc_ids"]:
                rep["equivalent_doc_ids"].append(did)
            rep["merged_from_count"] = len(rep["equivalent_doc_ids"])
            # 若后来这条 bm25 更高，换成它作代表（保留真实 id/页码/来源），
            # 但 equivalent_doc_ids 仍保留该内容组全部 doc_id。
            if bm25(h) > bm25(rep):
                equiv = list(rep["equivalent_doc_ids"])
                cur["duplicates"].append({
                    "chunk_id": rep.get("chunk_id"),
                    "doc_id": rep.get("doc_id"),
                    "unit_index": rep.get("unit_index"),
                    "course_code": rep.get("course_code"),
                    "rank": rep.get("rank"),
                })
                rep.clear()
                rep.update(dict(h))
                rep["equivalent_doc_ids"] = equiv
                rep["merged_from_count"] = len(equiv)

    merged = sum(len(v["duplicates"]) for v in dup_groups.values())
    return {
        "representatives": reps,
        "duplicates": [d for v in dup_groups.values() for d in v["duplicates"]],
        "by_chunk_dropped": chunk_dropped,
        "by_content_merged": merged,
        "content_groups": [
            {"course_code": k[0], "heading": k[1][:80], "body": k[2][:80],
             "representative_chunk_id": v["representative"].get("chunk_id"),
             "representative_doc_id": v["representative"].get("doc_id"),
             "equivalent_doc_ids": list(v["representative"].get("equivalent_doc_ids") or []),
             "n_duplicates": len(v["duplicates"])}
            for k, v in dup_groups.items() if v["duplicates"]
        ],
    }


def fuse_candidates(route_hits: Dict[str, Sequence[Dict[str, Any]]], *,
                    fusion: str = DEFAULT_FUSION,
                    rrf_k: int = RRF_K,
                    exact_terms: Sequence[str] = ()) -> Dict[str, Any]:
    """两路候选融合（可解释，带对照）。

    strategy = "union_bm25"：
        两路结果并集，按各自 bm25 最高分降序；同一 chunk 只保留最高分。
        精确匹配项（ASCII 型号/报警号、术语短语）命中时给可解释的排序加成。
    strategy = "rrf"：
        标准 RRF k=60，按每条在各路的**名次**求和，与分数量纲无关。
        同样叠加精确匹配加成。

    返回 {"hits": [...], "fusion", "rrf_k", "per_hit": [...], "n_candidates"}
    每个 hit 附加只读观测字段：fusion_score / routes / exact_match / rank_in_route。
    """
    if fusion not in VALID_FUSIONS:
        raise ValueError("unknown fusion: %r (valid=%s)" % (fusion, VALID_FUSIONS))

    chunk_meta: Dict[Tuple[str, int], Dict[str, Any]] = {}
    route_order: Dict[str, List[Tuple[str, int]]] = {}
    for route, hits in route_hits.items():
        seen_in_route = set()
        order: List[Tuple[str, int]] = []
        for h in hits:
            key = (str(h.get("doc_id") or ""), int(h.get("unit_index") or 0))
            if key in seen_in_route:
                continue
            seen_in_route.add(key)
            order.append(key)
            m = chunk_meta.setdefault(key, {"hit": dict(h), "best_bm25": bm25(h),
                                            "ranks": {}, "routes": []})
            m["routes"].append(route)
            if bm25(h) > m["best_bm25"]:
                m["best_bm25"] = bm25(h)
                m["hit"] = dict(h)
        route_order[route] = order
        for pos, key in enumerate(order, start=1):
            chunk_meta[key]["ranks"][route] = pos

    # 只对「真实 ASCII 型号/报警号」做完整词精确匹配；中文术语短语
    # 不参与加成（否则任何含该术语的页都会被误判成精确命中）。
    exact_l: List[str] = []
    for t in exact_terms:
        st = str(t).strip().strip('"')
        if st and ASCII_WORD.fullmatch(st) and len(st) >= 2:
            exact_l.append(st.lower())
    per_hit: List[Dict[str, Any]] = []
    for key, m in chunk_meta.items():
        h = m["hit"]
        ranks = [m["ranks"][r] for r in sorted(m["ranks"])]
        if fusion == FUSION_RRF:
            score = rrf_score(ranks, rrf_k)
        else:
            score = m["best_bm25"]   # bm25 越接近 0 越好，保持降序口径
        # 精确匹配优先：命中真实型号/报警号/术语短语的可解释加成
        text = (str(h.get("heading") or "") + " " +
                str(h.get("body_text") or "")).lower()
        # 完整词边界匹配（ASCII 型号/报警号），避免 "led" 命中 "led灯" 之类
        # 的任意子串就把无关页抬上来。
        exact_hit = any(
            re.search(r"(?<![0-9a-z])" + re.escape(t) + r"(?![0-9a-z])", text)
            for t in exact_l)
        if exact_hit:
            score += EXACT_MATCH_BONUS_RANK
        out = dict(h)
        out["fusion_score"] = float(score)
        out["routes"] = list(m["routes"])
        out["rank_in_route"] = dict(m["ranks"])
        out["best_bm25"] = float(m["best_bm25"])
        out["exact_match"] = exact_hit
        per_hit.append(out)

    # 两种策略都是「分数越大越靠前」：union_bm25 的 bm25 是负数，
    # 精确加成把精确行抬到正数区，仍然正确；RRF 分数恒正。
    per_hit.sort(key=lambda x: (-x["fusion_score"],
                               str(x.get("doc_id") or ""),
                               int(x.get("unit_index") or 0)))
    return {
        "hits": per_hit,
        "fusion": fusion,
        "rrf_k": rrf_k,
        "per_hit": per_hit,
        "n_candidates": len(per_hit),
        "route_sizes": {r: len(o) for r, o in route_order.items()},
    }
