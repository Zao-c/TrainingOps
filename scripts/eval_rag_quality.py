#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Phase-02 RAG 检索质量评测（可重复执行）。

用法（仓库根目录）：
    .venv/Scripts/python.exe scripts/eval_rag_quality.py --mode baseline
    .venv/Scripts/python.exe scripts/eval_rag_quality.py --mode improved

    --out <path>   把完整 JSON（含逐样本/失败案例）写到指定文件
    --k <int>      top_k（默认 5）
    --no-db-check  仅用于纯指标单测（不跑库）

真实链路：RealLibraryRAGService + assets/real/library.db（156MB，只读）。
PG 集成本会话无 V2_PG_* 凭据，NOT PERFORMED，脚本不读任何 .env / 凭据文件。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.rag.eval import metrics, runner  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="RAG quality evaluation")
    ap.add_argument("--mode", choices=("baseline", "improved"), required=True)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--out", default="")
    ap.add_argument("--db", default=runner.DEFAULT_DB)
    ap.add_argument("--golden", default=runner.DEFAULT_GOLDEN)
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("ERROR: real library db not found: " + args.db, file=sys.stderr)
        return 2
    result = runner.run_evaluation(
        args.mode, k=args.k, db_path=args.db, golden_path=args.golden)

    m = result["metrics"]
    print("=" * 72)
    print("RAG QUALITY EVAL | mode=%s | k=%d | db=%s"
          % (result["mode"], result["k"], os.path.basename(result["db_path"])))
    print("query_fn=%s | samples=%d (positive=%d, negative=%d, unanswerable=%d)"
          % (result["query_fn"], m["n_samples"], m["n_positive"],
             m["n_negative"], m["n_unanswerable"]))
    print("-" * 72)
    print("Recall@%d(mean)            = %.4f" % (args.k, m["recall_at_k_mean"]))
    print("Precision@%d(mean)         = %.4f" % (args.k, m["precision_at_k_mean"]))
    print("MRR                        = %.4f" % m["mrr"])
    print("positive_full_recall_rate  = %.4f" % m["positive_full_recall_rate"])
    print("irrelevant_rate(micro)     = %.4f  (%d/%d citations)"
          % (m["irrelevant_citation_rate_micro"],
             m["total_irrelevant_citations"], m["total_returned_citations"]))
    print("irrelevant_rate(macro)     = %.4f" % m["irrelevant_citation_rate_macro"])
    print("cross_course_error_cites   = %d  (samples=%d)"
          % (m["cross_course_error_citations_total"],
             m["samples_with_cross_course_error"]))
    print("course_mismatch_cites      = %d" % m["course_mismatch_citations_total"])
    print("abstain_accuracy(no-answer)= %.4f" % m["abstain_accuracy_on_no_answer"])
    print("false_citation_rate        = %.4f" % m["false_citation_rate_on_no_answer"])
    print("latency_ms mean/p50/p95/max = %.2f / %.2f / %.2f / %.2f"
          % (m["latency_ms_mean"], m["latency_ms_p50"],
             m["latency_ms_p95"], m["latency_ms_max"]))
    print("n_failures                 = %d" % m["n_failures"])
    print("-" * 72)
    print("FAILURE SAMPLES (%d):" % len(result["failures"]))
    for f in result["failures"]:
        print("  [%s] %s | %s | reasons=%s"
              % (f["id"], f["query"][:46], f["relevance"],
                 ";".join(f["failure_reasons"])))
        print("      expected=%s" % ",".join(f["expected_evidence"]))
        print("      retrieved=%s" % ",".join(f["retrieved_ids"]))
    print("=" * 72)

    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1)
        print("WROTE JSON: " + os.path.abspath(args.out))
    else:
        # 不指定 --out 时，把完整 JSON 的紧凑摘要打到 stdout，便于真实留证
        print("FULL_METRICS_JSON=" + json.dumps(m, ensure_ascii=False,
                                               sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
