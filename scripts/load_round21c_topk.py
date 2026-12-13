# -*- coding: utf-8 -*-
"""task-18 负载评估：6 子问题 × 10 候选的 DB 查询数 / 延迟 / 资源。

用真实库，模拟多问句场景（6 个子问题逐个检索）。
每组重复 5 轮，报告 P50/P95 波动范围（G10 门槛要求）。
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")

#: 6 个真实子问题（覆盖不同课程，模拟多问句场景）
SUBS = [
    "示教器是什么",
    "整流滤波稳压电路的作用",
    "工件坐标系如何标定",
    "轨迹规划 碰撞检测",
    "急停按钮的作用",
    "PLC 与机器人的通讯方式",
]

ROUNDS = 5


def _ctx():
    return TrustedContext.from_session("u-perf21c", "student", "TENANT-SYN",
                                       ["C1-SYN"], "TRC-P21C", "REQ-P21C")


def _scope():
    return MaterialScope(course_codes=("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"))


def measure(candidate_k):
    """跑一轮：6 个子问题，返回 (总耗时ms, 每子问题ms, 总引用数, 总候选数)。"""
    svc = RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                material_scope=_scope(), candidate_k=candidate_k)
    per = []
    n_cit = 0
    n_cand = 0
    for q in SUBS:
        t0 = time.perf_counter()
        r = svc.search(q, "TV-SYN-001")
        per.append((time.perf_counter() - t0) * 1000.0)
        n_cit += r.get("n_citations", 0)
        n_cand += r.get("n_candidates", 0)
    return sum(per), per, n_cit, n_cand


def main():
    out = {"rounds": ROUNDS, "n_subs": len(SUBS), "variants": {}}
    for k in (3, 5, 10):
        totals = []
        per_round = []
        cit = cand = 0
        for _ in range(ROUNDS):
            total, per, nc, nd = measure(k)
            totals.append(total)
            per_round.append(per)
            cit, cand = nc, nd
        totals.sort()
        out["variants"]["k=%d" % k] = {
            "total_p50_ms": round(statistics.median(totals), 2),
            "total_p95_ms": round(totals[int(len(totals) * 0.95) - 1]
                                  if len(totals) > 1 else totals[-1], 2),
            "total_min_ms": round(totals[0], 2),
            "total_max_ms": round(totals[-1], 2),
            "per_sub_p50_ms": round(statistics.median(
                [x for row in per_round for x in row]), 2),
            "n_citations_total": cit,
            "n_candidates_total": cand,
            "db_queries_per_round": len(SUBS),   # 每个子问题 1 次主 SQL
        }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    p = os.path.join(ROOT, "reports", "phase-01", "round21c-a-load.json")
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\n写入:", p)

    # 对比摘要
    print()
    print("=" * 70)
    print("负载对比（6 子问题 × N 候选，%d 轮重复）" % ROUNDS)
    print("=" * 70)
    print("%-8s %-12s %-12s %-12s %-14s" % (
        "候选数", "总P50(ms)", "总P95(ms)", "波动范围", "候选/引用总数"))
    for k in (3, 5, 10):
        v = out["variants"]["k=%d" % k]
        print("%-8d %-12s %-12s %-12s %-14s" % (
            k, v["total_p50_ms"], v["total_p95_ms"],
            "%.1f~%.1f" % (v["total_min_ms"], v["total_max_ms"]),
            "%d/%d" % (v["n_candidates_total"], v["n_citations_total"])))


if __name__ == "__main__":
    main()
