# -*- coding: utf-8 -*-
"""RAG-RETRIEVAL-ROUTING-06 独立盲测多方案对照评测（task-16 / Teammate C）。

设计纪律（写给审查者 / Lead 复核）
------------------------------------------------------------------
* 只读真实库 assets/real/library.db 与真实 RealLibraryRAGService；不读 .env /
  凭据文件、不改 pg_hba.conf、不设假 DSN。PG 集成 NOT PERFORMED。
* 三方案 baseline / improved(当前候选) / multipath(新方案) 同口径：
  同一盲测集、同一 K、同一授权、同一库；唯一变量是查询/融合模式。
* **绝不以样本条数多作为有效理由**：报告逐样本 delta + 配对 bootstrap 置信
  区间，禁止只报均值；跨课程错误引用恒为 0 是硬护栏。
* 冻结协议：split=blind 样本在开发/调参阶段一律不可见；只有显式
  --purpose final_evaluation 才放行，且首次评测写入 .frozen_state.json
  （golden_sha256 + 首次时间），重复评测直接拒绝。sha256 与冻结元数据
  evaluations/phase-04/rag_round06_blind.frozen.json 必须一致。
* 不硬编码任何题面/答案/doc_id/chunk_id；模式 capability 动态探测，
  multipath 尚未落盘时如实报 NOT AVAILABLE，绝不伪造结果或静默退化成别的模式。

用法（仓库根 training-ai-platform-v2）：
  # 开发期：不允许跑盲测（会直接拒绝）
  .venv/Scripts/python.exe scripts/eval_round06.py --mode baseline
  # 最终评测（唯一一次，写冻结状态 + 归档）：
  .venv/Scripts/python.exe scripts/eval_round06.py --purpose final_evaluation \
      --out reports/phase-04/test-evidence/independent-eval-round06.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import sys
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.rag.eval import metrics, runner  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLIND = os.path.join(REPO_ROOT, "evaluations", "phase-04",
                     "rag_round06_blind.jsonl")
FROZEN_META = os.path.join(REPO_ROOT, "evaluations", "phase-04",
                           "rag_round06_blind.frozen.json")
FROZEN_STATE = os.path.join(REPO_ROOT, "evaluations", "phase-04",
                            ".frozen_state.json")
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

MODES = ("baseline", "improved", "multipath")
FINAL_PURPOSE = "final_evaluation"
VALID_SPLITS = ("blind", "final")


# --------------------------------------------------------------------------- #
# 冻结协议
# --------------------------------------------------------------------------- #
class FrozenViolation(RuntimeError):
    """违反盲测冻结协议（开发期偷看 / 重复最终评测 / 指纹不匹配）。"""


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load_blind(*, require_frozen: bool = True) -> List[Dict[str, Any]]:
    """加载 phase-04 盲测集并校验 frozen/split 字段（不改文件）。"""
    samples: List[Dict[str, Any]] = []
    with open(BLIND, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            s = json.loads(line)
            for key in ("id", "query", "course_code", "identity",
                        "expected_evidence", "relevance"):
                if key not in s:
                    raise ValueError("%s:%d missing %s" % (BLIND, lineno, key))
            if require_frozen:
                if s.get("frozen") is not True or not s.get("frozen_at"):
                    raise FrozenViolation(
                        "%s:%d 缺 frozen=true / frozen_at（冻结协议）" % (BLIND, lineno))
                if s.get("split") not in VALID_SPLITS:
                    raise FrozenViolation(
                        "%s:%d split=%r 不在 blind/final" % (BLIND, lineno, s.get("split")))
            if s["relevance"] not in metrics.VALID_RELEVANCE:
                raise ValueError("%s:%d bad relevance" % (BLIND, lineno))
            if s["relevance"] == metrics.POSITIVE and not s["expected_evidence"]:
                raise ValueError("%s:%d positive without evidence" % (BLIND, lineno))
            if s["relevance"] in metrics.NO_ANSWER_LABELS and s["expected_evidence"]:
                raise ValueError("%s:%d no-answer with evidence" % (BLIND, lineno))
            # 与 runner.load_dataset 的契约对齐（task_version_id 是服务必填）
            s.setdefault("task_version_id", "TV-SYN-001")
            s.setdefault("split", "blind")
            samples.append(s)
    ids = [s["id"] for s in samples]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate sample ids in blind set")
    return samples


def verify_freeze() -> Dict[str, Any]:
    """核验文件指纹与冻结元数据一致（真实 stdout 可复核）。"""
    with open(FROZEN_META, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    actual = _sha256(BLIND)
    if meta.get("golden_sha256") != actual:
        raise FrozenViolation(
            "golden_sha256 mismatch: meta=%s actual=%s（盲测集被改动过）"
            % (meta.get("golden_sha256"), actual))
    if not meta.get("frozen") or not meta.get("frozen_at"):
        raise FrozenViolation("冻结元数据缺 frozen/frozen_at")
    return meta


def guard_final_once(purpose: str, golden_sha: str) -> Dict[str, Any]:
    """最终评测唯一一次封印：写 .frozen_state.json，重复即拒绝。

    开发期（purpose != final_evaluation）直接拒绝跑盲测 —— A/B 调参不得使用。
    """
    if purpose != FINAL_PURPOSE:
        raise FrozenViolation(
            "盲测集在开发/调参阶段不可见：必须显式 --purpose final_evaluation"
            "（A/B 调参请用 phase-03 dev 集，不得使用本盲测集）")
    state: Dict[str, Any] = {"schema_version": "rag-eval-frozen/1",
                             "evaluations": {}}
    if os.path.exists(FROZEN_STATE):
        with open(FROZEN_STATE, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    evs = state.setdefault("evaluations", {})
    if golden_sha in evs:
        raise FrozenViolation(
            "该盲测集指纹已完成过最终评测，禁止重复评测（test-first-eval-only）: "
            + json.dumps(evs[golden_sha], ensure_ascii=False))
    now = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    evs[golden_sha] = [{"at": now, "golden_sha256": golden_sha,
                        "purpose": FINAL_PURPOSE, "modes": list(MODES),
                        "by": "teammate-c / scripts/eval_round06.py"}]
    os.makedirs(os.path.dirname(FROZEN_STATE), exist_ok=True)
    with open(FROZEN_STATE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    return evs[golden_sha][0]


# --------------------------------------------------------------------------- #
# 模式能力探测（不硬编码、不静默退化）
# --------------------------------------------------------------------------- #
def mode_capability(mode: str) -> Dict[str, Any]:
    """动态探测某模式当前是否可用；不可用时如实说明，绝不伪造结果。

    * baseline / improved：query_mode 构造参数（runner.resolve_query_fn）。
    * multipath：B 的 task-15 能力挂在 RealLibraryRAGService.search() 上的
      multipath=True / fusion 关键字参数，**不是** 第三个 query_mode 取值。
      用 inspect.signature 探测，绝不当成 query_mode 传给 __init__。
    """
    cap: Dict[str, Any] = {"mode": mode, "available": False, "reason": ""}
    if mode in ("baseline", "improved"):
        try:
            fn = runner.resolve_query_fn(mode)
            cap.update({"available": True, "query_fn": getattr(fn, "__name__", repr(fn))})
        except Exception as exc:  # pragma: no cover - defensive
            cap["reason"] = "resolve_query_fn failed: %r" % exc
        return cap
    # multipath: 检查 search() 是否有 multipath / fusion 关键字参数
    try:
        import inspect
        from src.rag import library_service as ls
        params = inspect.signature(ls.RealLibraryRAGService.search).parameters
        if "multipath" in params and "fusion" in params:
            from src.rag import retrieval as RET
            fusion = getattr(RET, "DEFAULT_FUSION", "rrf")
            cap.update({"available": True,
                        "reason": "search(multipath=True, fusion=%r)" % fusion,
                        "fusion": fusion})
            return cap
        cap["reason"] = ("search() 无 multipath/fusion 参数: %r" % sorted(params))
    except Exception as exc:
        cap["reason"] = "multipath capability probe failed: %r" % exc
    return cap


# --------------------------------------------------------------------------- #
# 指标计算（复用 metrics 纯函数，不另造口径）
# --------------------------------------------------------------------------- #
def _per_sample_scores(result: Dict[str, Any], k: int) -> Dict[str, Dict[str, float]]:
    """从 runner 结果抽取每条样本在给定 K 下的核心指标。"""
    out: Dict[str, Dict[str, float]] = {}
    for row in result["per_sample"]:
        exp = set(str(x) for x in row["expected_evidence"])
        cites = [type("C", (), {"chunk_id": c["chunk_id"],
                                "course_code": c.get("course_code")})()
                 for c in row["citations"][:k]]
        ids = [c.chunk_id for c in cites]
        rel = row["relevance"]
        hits = sum(1 for cid in ids if cid in exp)
        rr = 0.0
        for rank, cid in enumerate(ids, 1):
            if cid in exp:
                rr = 1.0 / rank
                break
        # 误引用率：positive 用「非期望引用 / K」；no-answer/negative 用「返回即误引用」
        if rel == metrics.POSITIVE:
            false_rate = (len(ids) - hits) / k if k else 0.0
        else:
            false_rate = 1.0 if ids else 0.0
        abstain = 1.0 if not ids else 0.0
        out[row["id"]] = {
            "recall": hits / len(exp) if exp else 0.0,
            "precision": hits / k if k else 0.0,
            "rr": rr,
            "false_citation_rate": false_rate,
            "abstain": abstain,
            "n_citations": len(ids),
        }
    return out


def aggregate_scores(result: Dict[str, Any], k: int) -> Dict[str, float]:
    """三方案统一口径聚合（不混用 K；不把样本条数当有效理由）。"""
    s = _per_sample_scores(result, k)
    pos = [v for sid, v in s.items()
           if next(r for r in result["per_sample"] if r["id"] == sid)["relevance"] == metrics.POSITIVE]
    noa = [v for sid, v in s.items()
           if next(r for r in result["per_sample"] if r["id"] == sid)["relevance"] in metrics.NO_ANSWER_LABELS]
    mean = lambda xs, key: (sum(x[key] for x in xs) / len(xs)) if xs else 0.0
    return {
        "k": k,
        "n_samples": len(s),
        "n_positive": len(pos),
        "n_no_answer": len(noa),
        "recall_at_k": mean(pos, "recall"),
        "precision_at_k": mean(pos, "precision"),
        "mrr": mean(pos, "rr"),
        "false_citation_rate": mean(list(s.values()), "false_citation_rate"),
        "abstain_rate_on_no_answer": mean(noa, "abstain"),
        "total_citations": sum(v["n_citations"] for v in s.values()),
        "cross_course_error_citations": result["metrics"].get(
            "cross_course_error_citations_total", None),
    }


def paired_delta(base: Dict[str, Dict[str, float]],
                 cand: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    """逐样本配对差值 + 配对 bootstrap 95% 置信区间（标准库，固定种子可复现）。

    返回每个指标的：mean_delta、ci95、improved/unchanged/regressed 样本 id 列表。
    单个样本 1.0 -> 0 的退化必须逐条列名，不许被均值掩盖。
    """
    keys = ("recall", "precision", "rr", "false_citation_rate", "abstain")
    rng = random.Random(20261110)
    n_boot = 2000
    out: Dict[str, Any] = {}
    ids = sorted(set(base) & set(cand))
    for key in keys:
        diffs = [cand[i][key] - base[i][key] for i in ids]
        mean_d = sum(diffs) / len(diffs) if diffs else 0.0
        boots = []
        for _ in range(n_boot):
            sample = [diffs[rng.randrange(len(diffs))] for _ in diffs] if diffs else [0.0]
            boots.append(sum(sample) / len(sample))
        boots.sort()
        lo = boots[int(0.025 * len(boots))] if boots else 0.0
        hi = boots[min(len(boots) - 1, int(0.975 * len(boots)))] if boots else 0.0
        # 对 false_citation_rate，差值 <0 是改善；其余 >0 是改善
        better = (lambda d: d < -1e-9) if key == "false_citation_rate" else (lambda d: d > 1e-9)
        worse = (lambda d: d > 1e-9) if key == "false_citation_rate" else (lambda d: d < -1e-9)
        out[key] = {
            "mean_delta": mean_d,
            "ci95": [lo, hi],
            "improved_ids": [i for i, d in zip(ids, diffs) if better(d)],
            "regressed_ids": [i for i, d in zip(ids, diffs) if worse(d)],
            "unchanged_ids": [i for i, d in zip(ids, diffs) if abs(d) <= 1e-9],
        }
    return out


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def run_mode(mode: str, samples: Sequence[Dict[str, Any]], k: int,
             db_path: str, fusion: str = "rrf") -> Dict[str, Any]:
    """跑一个方案，返回与 runner.run_evaluation 同形的结构。

    * baseline / improved：runner.run_evaluation（显式 query_mode，不受环境变量影响）。
    * multipath：逐样本调用真实服务 search(multipath=True, fusion=...)，
      复用 metrics.evaluate_sample / aggregate 计算，K=3 与 K=5 由
      aggregate_scores() 从同一份 top-5 citations 分别切片计算（同口径）。
    """
    if mode in ("baseline", "improved"):
        return runner.run_evaluation(
            mode, k=k, db_path=db_path, golden_path=BLIND,
            samples=list(samples))

    # ---- multipath（B 的 search() 关键字参数，不是 query_mode）----
    import inspect
    import time
    from src.rag import library_service as ls
    from src.rag.eval import metrics as M
    params = inspect.signature(ls.RealLibraryRAGService.search).parameters
    assert "multipath" in params and "fusion" in params, (
        "multipath 接口未落盘；NOT AVAILABLE，不伪造结果")

    grants = runner.read_grants(db_path)
    per_sample: List[Dict[str, Any]] = []
    for s in samples:
        classes = [str(x) for x in s["identity"]]
        scope = runner.build_scope(grants, classes)
        allowed = runner.allowed_courses_for(grants, classes, db_path)
        # 底层 query_mode 用 improved（多路计划内部自己生成两路表达式），
        # 单路路径不会被调用；显式传参，不受 V2_RAG_QUERY_MODE 环境变量影响。
        svc = runner.build_service(classes, scope, db_path, query_mode="improved")
        t0 = time.perf_counter()
        res = svc.search(s["query"], s.get("task_version_id", "TV-SYN-001"),
                         top_k=k, multipath=True, fusion=fusion)
        latency = (time.perf_counter() - t0) * 1000.0
        citations = list(res.get("citations") or [])
        row = M.evaluate_sample(s, citations, k, allowed, latency_ms=latency)
        row["citations"] = [runner._cite_view(c) for c in citations[:k]]
        row["resolved"] = bool(res.get("resolved"))
        row["reason"] = res.get("reason")
        row["data_source"] = res.get("data_source")
        row["rag_multipath"] = res.get("rag_multipath")
        row["rag_fusion"] = res.get("rag_fusion")
        per_sample.append(row)
    failures = [{
        "id": r["id"], "query": r["query"], "relevance": r["relevance"],
        "category": r["category"], "course_code": r["course_code"],
        "expected_evidence": r["expected_evidence"],
        "retrieved_ids": r["retrieved_ids"],
        "retrieved_courses": r["retrieved_courses"],
        "failure_reasons": r["failure_reasons"], "citations": r["citations"],
    } for r in per_sample if r["is_failure"]]
    return {
        "mode": "multipath", "k": k, "db_path": db_path,
        "golden_path": BLIND, "db_exists": True,
        "query_fn": "search(multipath=True, fusion=%s)" % fusion,
        "metrics": M.aggregate(per_sample, k),
        "per_sample": per_sample, "failures": failures,
    }


def _self_check(db_path: str) -> int:
    """开发期自检：只验证三方案 capability + 用 phase-03 历史集跑一次 baseline。

    严格不消耗盲测封印：不加载 BLIND、不写 .frozen_state.json、不跑
    --purpose final_evaluation。Lead 明确允许用历史集做脚本自检。
    """
    hist = os.path.join(REPO_ROOT, "evaluations", "phase-03",
                        "rag_quality_golden.jsonl")
    print("SELF_CHECK (development, history set only; blind seal NOT touched)")
    print("HISTORY_SET=" + hist)
    with open(hist, encoding="utf-8") as fh:
        hist_samples = [json.loads(l) for l in fh if l.strip()]
    print("HISTORY_N=%d" % len(hist_samples))
    for m in MODES:
        cap = mode_capability(m)
        print("MODE_CAP %-9s available=%s reason=%s"
              % (m, cap["available"], cap.get("reason") or cap.get("query_fn", "")))
    r = runner.run_evaluation("baseline", k=5, db_path=db_path,
                              golden_path=hist, samples=hist_samples)
    print("BASELINE_HISTORY query_fn=%s recall@5=%.4f mrr=%.4f cross_course_error=%s"
          % (r["query_fn"], r["metrics"]["recall_at_k_mean"], r["metrics"]["mrr"],
             r["metrics"]["cross_course_error_citations_total"]))
    print("SELF_CHECK_OK (no blind evaluation performed)")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Round-06 blind multi-mode evaluation")
    ap.add_argument("--mode", default="all", choices=("all",) + MODES)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--db", default=REAL_DB)
    ap.add_argument("--purpose", default="", help="必须是 final_evaluation 才允许跑盲测")
    ap.add_argument("--out", default="", help="写完整 JSON 报告（含逐样本 delta / CI）")
    ap.add_argument("--self-check", action="store_true",
                    help="开发期自检：用 phase-03 历史集（非盲测）验证三方案能力，"
                         "不触碰冻结封印、不写 reports")
    args = ap.parse_args(argv)

    if args.self_check:
        return _self_check(args.db)

    if not os.path.exists(args.db):
        print("ERROR: real library db not found: " + args.db, file=sys.stderr)
        return 2
    samples = load_blind()
    meta = verify_freeze()
    print("=" * 78)
    print("ROUND06 BLIND EVAL | frozen_at=%s | sha256=%s | n=%d | splits=%s"
          % (meta["frozen_at"], meta["golden_sha256"], len(samples), meta["splits"]))
    from collections import Counter
    print("courses=%s | relevance=%s"
          % (json.dumps(dict(Counter(s["course_code"] for s in samples)), ensure_ascii=False, sort_keys=True),
             json.dumps(dict(Counter(s["relevance"] for s in samples)), ensure_ascii=False, sort_keys=True)))
    print("PURPOSE=%s" % (args.purpose or "(none -> development phase)"))

    # 冻结封印：开发期拒绝；最终评测唯一一次
    seal = guard_final_once(args.purpose, meta["golden_sha256"])
    print("FROZEN_SEAL=%s" % json.dumps(seal, ensure_ascii=False))

    modes = list(MODES) if args.mode == "all" else [args.mode]
    caps = {m: mode_capability(m) for m in modes}
    for m, c in caps.items():
        print("MODE_CAP %-9s available=%s reason=%s"
              % (m, c["available"], c.get("reason") or c.get("query_fn", "")))

    results: Dict[str, Any] = {}
    for m in modes:
        if not caps[m]["available"]:
            print("MODE %-9s SKIPPED (NOT AVAILABLE) -> 不伪造结果" % m)
            results[m] = {"available": False, "reason": caps[m]["reason"]}
            continue
        print("-" * 78)
        print("RUNNING %s (k=%d, query_mode=%s)" % (m, args.k, m))
        r = run_mode(m, samples, args.k, args.db,
                     fusion=caps[m].get("fusion", "rrf"))
        results[m] = {"available": True, "query_fn": r["query_fn"],
                      "metrics": r["metrics"], "per_sample": r["per_sample"],
                      "failures": r["failures"]}
        for k in (3, 5):
            a = aggregate_scores(r, k)
            print("  %s K=%d | Recall=%.4f Precision=%.4f MRR=%.4f "
                  "false_cite=%.4f abstain=%.4f cites=%d cross_course_error=%s"
                  % (m, k, a["recall_at_k"], a["precision_at_k"], a["mrr"],
                     a["false_citation_rate"], a["abstain_rate_on_no_answer"],
                     a["total_citations"], a["cross_course_error_citations"]))
        # Q10 / 同页去重口径：逐条列出 1.0->0 的样本由 delta 报告承担，此处不特殊处理
        print("  n_failures=%d failure_ids=%s"
              % (len(r["failures"]), [f["id"] for f in r["failures"]]))

    # 逐样本 delta + 配对 CI（baseline 为对照；candidate 逐个比）
    report: Dict[str, Any] = {
        "schema_version": "rag-round06-blind-eval/1",
        "generated_at": seal["at"],
        "golden_sha256": meta["golden_sha256"],
        "frozen_at": meta["frozen_at"],
        "k": args.k,
        "db": os.path.basename(args.db),
        "n_samples": len(samples),
        "modes": {m: {"available": caps[m]["available"], "reason": caps[m].get("reason", "")}
                  for m in modes},
        "aggregates": {},
        "paired_deltas_vs_baseline": {},
        "per_sample": {},
        "notes": [
            "不以样本条数多作为有效理由；逐样本 delta 与配对 bootstrap 95% CI 并列。",
            "cross_course_error_citations 恒为 0 是硬护栏（SQL 授权下推），任一模式非 0 即判失败。",
            "Q10 口径：5 份同页不同导出副本，按内容去重后代表页语义等价但 chunk_id 不同；"
            "若标注只保留一个 id，Recall 会变 0，属标注口径而非检索退化，报告如实写明，"
            "不要求关掉去重。",
            "PG 集成 NOT PERFORMED（无 V2_PG_* DSN；未读凭据文件 / 未改 pg_hba.conf / 未设假 DSN）。",
        ],
    }
    if results.get("baseline", {}).get("available"):
        br = results["baseline"]
        report["aggregates"]["baseline"] = {str(k): aggregate_scores(br, k) for k in (3, 5)}
        base3 = _per_sample_scores(br, 3)
        base5 = _per_sample_scores(br, 5)
        report["per_sample"]["baseline"] = {"k3": base3, "k5": base5}
        for m in modes:
            if m == "baseline" or not results.get(m, {}).get("available"):
                continue
            cr = results[m]
            report["aggregates"][m] = {str(k): aggregate_scores(cr, k) for k in (3, 5)}
            c3, c5 = _per_sample_scores(cr, 3), _per_sample_scores(cr, 5)
            report["per_sample"][m] = {"k3": c3, "k5": c5}
            report["paired_deltas_vs_baseline"][m] = {
                "k3": paired_delta(base3, c3),
                "k5": paired_delta(base5, c5),
            }
            for k, bd, cd in ((3, base3, c3), (5, base5, c5)):
                reg = [i for i in sorted(bd) if cd[i]["recall"] < bd[i]["recall"] - 1e-9]
                print("DELTA %-9s K=%d recall mean_delta=%+.4f regressed_ids=%s"
                      % (m, k,
                         sum(cd[i]["recall"] - bd[i]["recall"] for i in sorted(bd)) / len(bd),
                         reg))

    out_path = args.out or os.path.join(
        REPO_ROOT, "reports", "phase-04", "test-evidence",
        "independent-eval-round06.json")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    # 精简 per_sample（避免把 citation 正文写进报告，只留指标与 id）
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print("WROTE " + out_path)
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
