#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Phase-03 多方案同口径 RAG 检索评测（RAG-QUALITY-GATE-05 / Teammate B）。

与 phase-02 的 scripts/eval_rag_quality.py 的关系
------------------------------------------------
* metrics 口径**完全复用** src/rag/eval/metrics.py，本脚本一行未改指标定义；
* phase-02 脚本只跑 baseline|improved 单方案，本脚本增加：split 选择、冻结协议、
  逐样本 A/B delta、数据集审计、门槛判定；
* 原脚本保持原样（既有语义不变），本脚本是**新增**入口。

用法（仓库根目录）
------------------
  # 开发阶段：只能看 dev（test 被冻结协议挡住）
  .venv/Scripts/python.exe scripts/eval_rag_quality_multi.py --split dev --mode baseline
  .venv/Scripts/python.exe scripts/eval_rag_quality_multi.py --split dev --mode candidate

  # 逐样本 A/B（一次跑两侧并写 delta）
  .venv/Scripts/python.exe scripts/eval_rag_quality_multi.py --split dev --ab

  # 最终评测：test 集只跑一次（必须显式 --purpose final_evaluation）
  .venv/Scripts/python.exe scripts/eval_rag_quality_multi.py \
      --split test --ab --purpose final_evaluation --out reports/phase-03/rag_quality_ab.json

  # 数据集审计（取证 + 答案泄漏 + 冻结元数据）
  .venv/Scripts/python.exe scripts/eval_rag_quality_multi.py --audit

冻结纪律（代码强制，不靠自觉）
------------------------------
* --split test / all 必须带 --purpose final_evaluation，否则 FrozenTestSetError；
* test 每跑一次会写 evaluations/phase-03/.frozen_state.json，同 (数据集指纹, mode)
  复跑直接报错；--dry-run 只检查不写盘；
* 数据集 sha256 与 rag_quality_frozen.json 不一致时拒绝评测（防止冻结后改题）。

PG：本会话无 V2_PG_* 凭据，且安全系统明确阻断读取凭据文件 → PostgreSQL 相关
集成 NOT PERFORMED；本脚本不读 .env、不连 PG、不设假 DSN。
真实库 assets/real/library.db 全程 mode=ro 只读。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.rag.eval import frozen, metrics, runner  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_GOLDEN = os.path.join(REPO_ROOT, "evaluations", "phase-03",
                              "rag_quality_golden.jsonl")
DEFAULT_META = os.path.join(REPO_ROOT, "evaluations", "phase-03",
                            "rag_quality_frozen.json")
DEFAULT_OUT = os.path.join(REPO_ROOT, "reports", "phase-03", "rag_quality_ab.json")


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def load_meta(path: str):
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def print_metrics_block(title: str, metrics_: dict, k: int) -> None:
    print("-" * 72)
    print(title)
    print("  Recall@%d(mean)            = %.4f" % (k, metrics_["recall_at_k_mean"]))
    print("  Precision@%d(mean)         = %.4f" % (k, metrics_["precision_at_k_mean"]))
    print("  MRR                        = %.4f" % metrics_["mrr"])
    print("  positive_full_recall_rate  = %.4f" % metrics_["positive_full_recall_rate"])
    print("  irrelevant_rate(micro)     = %.4f  (%d/%d citations)"
          % (metrics_["irrelevant_citation_rate_micro"],
             metrics_["total_irrelevant_citations"],
             metrics_["total_returned_citations"]))
    print("  irrelevant_rate(macro)     = %.4f"
          % metrics_["irrelevant_citation_rate_macro"])
    print("  cross_course_error_cites   = %d  (samples=%d)"
          % (metrics_["cross_course_error_citations_total"],
             metrics_["samples_with_cross_course_error"]))
    print("  course_mismatch_cites      = %d"
          % metrics_["course_mismatch_citations_total"])
    print("  abstain_accuracy(no-answer)= %.4f"
          % metrics_["abstain_accuracy_on_no_answer"])
    print("  false_citation_rate        = %.4f"
          % metrics_["false_citation_rate_on_no_answer"])
    print("  latency_ms mean/p50/p95    = %.2f / %.2f / %.2f"
          % (metrics_["latency_ms_mean"], metrics_["latency_ms_p50"],
             metrics_["latency_ms_p95"]))
    print("  n_failures                 = %d / %d"
          % (metrics_["n_failures"], metrics_["n_samples"]))


def run_one(mode: str, samples, args) -> dict:
    return runner.run_evaluation(
        mode, k=args.k, db_path=args.db, golden_path=args.golden,
        samples=samples)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Phase-03 multi-mode RAG evaluation")
    ap.add_argument("--split", choices=("dev", "test", "all"), default="dev")
    ap.add_argument("--mode", choices=("baseline", "candidate", "improved"),
                    default="baseline")
    ap.add_argument("--ab", action="store_true",
                    help="run baseline and candidate, then per-sample diff")
    ap.add_argument("--purpose", default="",
                    help="must be final_evaluation to touch the frozen test split")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--db", default=runner.DEFAULT_DB)
    ap.add_argument("--golden", default=DEFAULT_GOLDEN)
    ap.add_argument("--meta", default=DEFAULT_META)
    ap.add_argument("--out", default="")
    ap.add_argument("--audit", action="store_true",
                    help="only run the dataset audit (no retrieval)")
    ap.add_argument("--dry-run", action="store_true",
                    help="check the freeze protocol without recording a test run")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("ERROR: real library db not found: " + args.db, file=sys.stderr)
        return 2
    if not os.path.exists(args.golden):
        print("ERROR: golden dataset not found: " + args.golden, file=sys.stderr)
        return 2

    # ---- 加载 + 冻结校验（任何不一致都在这里失败关闭） -------------------
    samples = frozen.load_frozen_dataset(args.golden)
    meta = load_meta(args.meta)
    print("=" * 72)
    print("PHASE-03 RAG EVAL | dataset=%s" % os.path.basename(args.golden))
    print("  samples=%d  dev=%d  test=%d" % (
        len(samples),
        frozen.split_counts(samples)[frozen.DEV],
        frozen.split_counts(samples)[frozen.TEST]))
    if meta is not None:
        try:
            frozen.verify_frozen_meta(samples, meta, args.golden)
            print("  frozen=true  frozen_at=%s" % meta.get("frozen_at"))
            print("  golden_sha256=%s" % meta.get("golden_sha256"))
        except frozen.FrozenTestSetError as exc:
            print("FROZEN VIOLATION: %s" % exc, file=sys.stderr)
            return 3
    else:
        print("  WARNING: no frozen meta file at %s" % args.meta)

    if args.audit:
        audit = frozen.audit_dataset(samples, args.db)
        print("-" * 72)
        print("DATASET AUDIT n_samples=%d problems=%d max_leak=%.3f"
              % (audit["n_samples"], audit["n_problem_samples"],
                 audit["max_leak_ratio"]))
        print("  by_course    " + json.dumps(audit["by_course"], ensure_ascii=False))
        print("  by_split     " + json.dumps(audit["by_split"], ensure_ascii=False))
        print("  by_relevance " + json.dumps(audit["by_relevance"], ensure_ascii=False))
        for p in audit["problems"]:
            print("  PROBLEM %s: %s" % (p["id"], "; ".join(p["issues"])))
        if args.out:
            os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".",
                        exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(audit, fh, ensure_ascii=False, indent=1)
            print("WROTE JSON: " + os.path.abspath(args.out))
        return 0 if audit["n_problem_samples"] == 0 else 4

    # ---- split 选择（冻结协议的执行点） ----------------------------------
    try:
        selected = frozen.select_split(samples, args.split,
                                       purpose=args.purpose or None)
    except frozen.FrozenTestSetError as exc:
        print("FROZEN VIOLATION: %s" % exc, file=sys.stderr)
        return 3
    print("  split=%s -> %d samples" % (args.split, len(selected)))

    # ---- test 集一次性封印 ----------------------------------------------
    sha = frozen.dataset_sha256(args.golden)
    if args.split in (frozen.TEST, "all"):
        modes = ("baseline", "improved") if args.ab else (
            runner.normalize_mode(args.mode),)
        for m in modes:
            try:
                frozen.guard_test_once(args.golden, sha256=sha, at=_now(),
                                       mode=m, record=not args.dry_run)
            except frozen.FrozenTestSetError as exc:
                print("FROZEN VIOLATION: %s" % exc, file=sys.stderr)
                return 3
        print("  test freeze: one-shot guard OK (record=%s)"
              % (not args.dry_run))

    modes = ["baseline", "improved"] if args.ab else [runner.normalize_mode(args.mode)]

    # ---- 跑评测 ----------------------------------------------------------
    results = {}
    for m in modes:
        res = run_one(m, selected, args)
        results[m] = res
        label = "MODE=%s" % m
        print_metrics_block(label, res["metrics"], args.k)
        print("  query_fn=%s" % res["query_fn"])
        if res["failures"]:
            print("  FAILURE SAMPLES (%d):" % len(res["failures"]))
            for f in res["failures"]:
                print("    [%s] %s | %s | %s"
                      % (f["id"], f["query"][:44], f["relevance"],
                         ";".join(f["failure_reasons"])))

    payload = {
        "schema_version": frozen.FROZEN_SCHEMA,
        "generated_at": _now(),
        "dataset": os.path.abspath(args.golden),
        "dataset_sha256": sha,
        "split": args.split,
        "purpose": args.purpose or None,
        "frozen": bool(meta and meta.get("frozen")),
        "frozen_at": (meta or {}).get("frozen_at"),
        "test_frozen": bool(meta and meta.get("frozen")),
        "k": args.k,
        "db_path": os.path.abspath(args.db),
        "n_samples_selected": len(selected),
        "modes": modes,
        "results": results,
    }

    # ---- 逐样本 A/B ------------------------------------------------------
    if args.ab:
        diff = frozen.diff_results(results["baseline"], results["improved"])
        verdict = frozen.gate_verdict(diff)
        payload["diff"] = diff
        payload["gate"] = verdict
        print("=" * 72)
        print("PER-SAMPLE DELTA  " + json.dumps(diff["delta_counts"],
                                               ensure_ascii=False))
        print("-" * 72)
        for row in diff["per_sample"]:
            br = row["baseline"]
            ca = row["candidate"]
            print("  [%-10s] %-9s %-8s recall %s -> %s | cites %d -> %d | %s"
                  % (row["id"], row["delta_class"], row["relevance"],
                     (("%.3f" % br["recall_at_k"]) if br["recall_at_k"] is not None
                      else "  n/a"),
                     (("%.3f" % ca["recall_at_k"]) if ca["recall_at_k"] is not None
                      else "  n/a"),
                     br["n_retrieved"], ca["n_retrieved"], row["attribution"]))
        if diff["regressions"]:
            print("-" * 72)
            print("REGRESSIONS (%d) — 逐条归因：" % len(diff["regressions"]))
            for r in diff["regressions"]:
                print("  [%s] %s" % (r["id"], r["query"]))
                print("      expected=%s" % ",".join(r["expected_evidence"]))
                print("      baseline=%s" % ",".join(r["baseline"]["retrieved_ids"]))
                print("      candidate=%s" % ",".join(r["candidate"]["retrieved_ids"]))
                print("      attribution=%s" % r["attribution"])
        print("-" * 72)
        print("GATE passed=%s reasons=%s" % (verdict["passed"],
                                             verdict["reasons"] or "none"))

    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".",
                    exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
        print("WROTE JSON: " + os.path.abspath(args.out))
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
