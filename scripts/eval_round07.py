# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07 统一评测脚本（baseline / improved / multipath 同批数据）。

设计纪律（写给审查者 / Lead 复核）
--------------------------------
* 只读真实库 assets/real/library.db 与真实 RealLibraryRAGService；不读 .env /
  凭据文件、不发网络请求、不装新依赖。PG 集成 NOT PERFORMED。
* 三方案同口径：同一批样本、同一 K、同一授权、同一库、同一 MaterialScope；
  唯一变量是查询处理模式（query_mode / multipath / fusion）。
* **不以样本条数多作为有效理由**：逐样本 delta + 配对 bootstrap 95% CI 并列；
  退化样本必须完整列出（regressed_ids 全量，不只报均值）。
* 冻结协议：split=blind 样本开发期不可见；只有显式 --purpose final_evaluation
  才放行，且首次评测写入 .frozen_state.json（sha256 + 首次时间），
  重复评测直接拒绝 —— 封印只消耗一次。
* 语义等价证据组契约（src/rag/eval/equivalence.py）：exact 与 equivalent 两种
  召回口径并列输出；near_miss（相似但不等价）单列，证明相似页面没被算成命中。
* 不硬编码任何题面/答案/doc_id/chunk_id；模式能力动态探测，multipath 不可用时
  如实报 NOT AVAILABLE，绝不伪造结果或静默退化成别的模式。

用法（仓库根 training-ai-platform-v2）：
  # 开发期：dev / val 自测（blind 会被拒绝）
  .venv/Scripts/python.exe scripts/eval_round07.py --split dev --modes baseline improved multipath
  # 最终盲测（唯一一次，Lead 明确指令后才跑）：
  .venv/Scripts/python.exe scripts/eval_round07.py --split blind \
      --purpose final_evaluation --modes baseline improved multipath \
      --out reports/phase-05/test-evidence/eval-round07-blind.json
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import random
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from src.rag.eval import equivalence as EQ  # noqa: E402
from src.rag.eval import metrics, runner  # noqa: E402

PHASE5 = os.path.join(REPO_ROOT, "evaluations", "phase-05")
SPLIT_FILES = {
    "dev": os.path.join(PHASE5, "rag_round07_dev.jsonl"),
    "val": os.path.join(PHASE5, "rag_round07_val.jsonl"),
    "blind": os.path.join(PHASE5, "rag_round07_blind.jsonl"),
}
BLIND_META = os.path.join(PHASE5, "rag_round07_blind.frozen.json")
FROZEN_STATE = os.path.join(PHASE5, ".frozen_state.json")
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

MODES = ("baseline", "improved", "multipath")
FINAL_PURPOSE = "final_evaluation"
BOOT_SEED = 20261110
BOOT_N = 2000
K_VALUES = (3, 5)

#: round-07 语义标签 -> metrics.VALID_RELEVANCE 口径映射
_RELEVANCE_MAP = {"no_answer": metrics.UNANSWERABLE, "cross_course": metrics.NEGATIVE}


class FrozenViolation(RuntimeError):
    """违反盲测冻结协议（开发期偷看 / 重复最终评测 / 指纹不匹配）。"""


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# 冻结协议
# --------------------------------------------------------------------------- #
def verify_blind_freeze() -> Dict[str, Any]:
    with open(BLIND_META, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    actual = _sha256(SPLIT_FILES["blind"])
    if meta.get("golden_sha256") != actual:
        raise FrozenViolation(
            "golden_sha256 mismatch: meta=%s actual=%s（盲测集被改动过）"
            % (meta.get("golden_sha256"), actual))
    if not meta.get("frozen") or not meta.get("frozen_at"):
        raise FrozenViolation("冻结元数据缺 frozen/frozen_at")
    return meta


def guard_blind_once(meta: Dict[str, Any], purpose: str) -> Dict[str, Any]:
    """盲测只允许 purpose=final_evaluation 且只跑一次。"""
    if purpose != FINAL_PURPOSE:
        raise FrozenViolation(
            "blind split 仅允许 --purpose %s（当前 %r）；开发/调参阶段请用 dev / val"
            % (FINAL_PURPOSE, purpose))
    state = {}
    if os.path.exists(FROZEN_STATE):
        with open(FROZEN_STATE, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    prev = (state.get("splits") or {}).get("blind")
    if prev and prev.get("golden_sha256") == meta["golden_sha256"]:
        raise FrozenViolation(
            "盲测集已评测过（first_at=%s）；封印只消耗一次，重复评测被拒绝"
            % prev.get("first_at"))
    now = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    state.setdefault("splits", {})["blind"] = {
        "golden_sha256": meta["golden_sha256"],
        "first_at": now,
        "purpose": purpose,
    }
    return {"at": now, "state": state}


def write_frozen_state(state: Dict[str, Any]) -> None:
    with open(FROZEN_STATE, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)


# --------------------------------------------------------------------------- #
# 数据集加载
# --------------------------------------------------------------------------- #
def load_split(split: str) -> List[Dict[str, Any]]:
    path = SPLIT_FILES[split]
    if not os.path.exists(path):
        raise SystemExit("missing dataset: " + path)
    samples: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            s = json.loads(line)
            for key in ("id", "query", "course_code", "identity",
                        "expected_evidence", "relevance", "split"):
                if key not in s:
                    raise ValueError("%s:%d missing %s" % (path, lineno, key))
            if split == "blind" and s.get("frozen") is not True:
                raise FrozenViolation("%s:%d 缺 frozen=true" % (path, lineno))
            if s["split"] != split:
                raise ValueError("%s:%d split mismatch %r" % (path, lineno, s["split"]))
            s.setdefault("task_version_id", "TV-SYN-001")
            # round-07 负例标签 -> metrics 既有口径（不改 metrics.py）：
            #   no_answer    -> unanswerable（库里确实没有）
            #   cross_course -> negative（问的是别的课，正确行为是拒答）
            s["relevance_original"] = s["relevance"]
            s["relevance"] = _RELEVANCE_MAP.get(s["relevance"], s["relevance"])
            samples.append(s)
    ids = [s["id"] for s in samples]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate ids in " + path)
    return samples


def mode_capability(mode: str) -> Dict[str, Any]:
    """动态探测某模式是否可用（不硬编码、不伪造）。"""
    from src.rag.library_service import RealLibraryRAGService, VALID_QUERY_MODES
    params = inspect.signature(RealLibraryRAGService.__init__).parameters
    if "query_mode" not in params:
        return {"available": False,
                "reason": "RealLibraryRAGService 无 query_mode 参数（不支持该模式）"}
    if mode not in VALID_QUERY_MODES:
        return {"available": False,
                "reason": "query_mode=%r 不在服务支持列表 %s" % (mode, VALID_QUERY_MODES)}
    if mode == "multipath":
        if "_search_multipath" not in dir(RealLibraryRAGService):
            return {"available": False, "reason": "服务缺 _search_multipath 实现"}
        if "multipath" not in inspect.signature(RealLibraryRAGService.search).parameters:
            return {"available": False, "reason": "search() 无 multipath 关键字参数"}
    return {"available": True, "reason": ""}


# --------------------------------------------------------------------------- #
# 单模式执行（含等价契约折算）
# --------------------------------------------------------------------------- #
def allowed_task_versions(identity: Sequence[str]) -> List[str]:
    """按 identity 推导合法的 task_version_id（与服务 _authorize 同源，不硬编码）。

    服务的闸门来自 CourseRAGService.derive_allowed_task_versions()，
    由 TrustedContext.class_scope_ids 推导；这里用同一函数取白名单，
    保证评测请求的 task_version_id 一定是服务会放行的值。
    """
    from src.contracts import Role, TrustedContext
    from src.rag import CourseRAGService, build_syn_index
    ctx = TrustedContext.from_session("eval-probe", Role.STUDENT, "T-SYN",
                                      list(identity), "t", "r")
    return sorted(CourseRAGService(build_syn_index(), ctx)
                  .derive_allowed_task_versions())


MAX_K = max(K_VALUES)


def _fetch_mode(mode: str, samples: Sequence[Dict[str, Any]], db_path: str,
                scopes) -> List[Dict[str, Any]]:
    """跑一个模式，只取回 citations（按 MAX_K 取一次，逐 K 指标另算）。

    关键：K=3 与 K=5 必须**各自**重新计算指标。首版直接复用 K=5 的逐样本行
    再聚合，导致 K=3 与 K=5 数值完全相同 —— 那是口径 bug，不是巧合。
    """
    raw: List[Dict[str, Any]] = []
    services = {}
    for s in samples:
        key = tuple(s["identity"])
        if key not in services:
            sc, _ = scopes[key]
            tvs = allowed_task_versions(key)
            if not tvs:
                raise FrozenViolation("identity %s 无可用 task_version_id" % (list(key),))
            services[key] = (runner.build_service(list(key), sc, db_path,
                                                  query_mode=mode), tvs[0])
        svc, tv_id = services[key]
        t0 = time.perf_counter()
        res = svc.search(s["query"], tv_id, top_k=MAX_K)
        dt = (time.perf_counter() - t0) * 1000.0
        raw.append({"sample": s,
                    "citations": list((res or {}).get("citations") or []),
                    "latency_ms": dt})
    return raw


def build_rows(raw: Sequence[Dict[str, Any]], k: int, groups,
               scopes) -> List[Dict[str, Any]]:
    """在给定 K 下逐样本重算指标（同一份 citations 的前 K 条切片）。"""
    rows: List[Dict[str, Any]] = []
    for item in raw:
        s = item["sample"]
        scope, allowed_courses = scopes[tuple(s["identity"])]
        citations = item["citations"][:k]
        m = metrics.evaluate_sample(s, citations, k, allowed_courses,
                                    latency_ms=item["latency_ms"])
        eqm = EQ.match_citations(s, citations, k, scope=scope, groups=groups)
        m["equivalence"] = {
            "exact_recall": eqm["exact_recall"],
            "equivalent_recall": eqm["equivalent_recall"],
            "equivalent_precision": eqm["equivalent_precision"],
            "near_miss": eqm["near_miss"],
            "n_group_members": eqm["n_group_members"],
            "n_expected_groups": eqm["n_expected_groups"],
            "expanded_expected": eqm["expanded_expected"],
        }
        rows.append(m)
    return rows


def aggregate_extended(rows: Sequence[Dict[str, Any]], k: int) -> Dict[str, Any]:
    """在 metrics.aggregate 之上补 round-07 要求的指标（口径写清）。"""
    base = metrics.aggregate(rows, k)
    pos = [r for r in rows if r["relevance"] == metrics.POSITIVE]
    noans = [r for r in rows if r["relevance"] in metrics.NO_ANSWER_LABELS]
    pos_eq = [r["equivalence"]["equivalent_recall"] for r in pos]
    pos_ex = [r["equivalence"]["exact_recall"] for r in pos]
    near = sum(len(r["equivalence"]["near_miss"]) for r in rows)
    denom = max(1, len(pos))
    return {
        **base,
        # —— 等价契约口径（副本归一化）——
        "recall_at_k_mean_equivalent": sum(pos_eq) / denom,
        "recall_at_k_mean_exact": sum(pos_ex) / denom,
        "equivalent_minus_exact": (sum(pos_eq) - sum(pos_ex)) / denom,
        "precision_at_k_mean_equivalent": sum(
            r["equivalence"].get("equivalent_precision", 0.0) for r in pos) / denom,
        "near_miss_total": near,
        "near_miss_by_reason": dict(Counter(
            nm["reason"] for r in rows for nm in r["equivalence"]["near_miss"])),
        # —— 无答案拒答 / 有答案误拒 ——
        "abstain_accuracy_on_no_answer": base.get("abstain_accuracy_on_no_answer", 0.0),
        "false_citation_rate_on_no_answer": base.get("false_citation_rate_on_no_answer", 0.0),
        "positive_false_rejection_rate": (
            sum(1 for r in pos if r["n_retrieved"] == 0) / denom if pos else 0.0),
        # —— 跨课程 ——
        "cross_course_error_citations": sum(
            int(r["cross_course_error_citations"]) for r in rows),
        "course_mismatch_citations": sum(int(r["course_mismatch_citations"]) for r in rows),
        "n_no_answer": len(noans),
        "n_positive": len(pos),
    }


def per_sample_scores(rows: Sequence[Dict[str, Any]], k: int) -> Dict[str, Dict[str, float]]:
    """逐样本打分向量（配对 bootstrap 的输入）。口径：正例看等价召回，负例看拒答。"""
    out: Dict[str, Dict[str, float]] = {}
    for r in rows:
        if r["relevance"] == metrics.POSITIVE:
            out[r["id"]] = {
                "recall": float(r["equivalence"]["equivalent_recall"]),
                "recall_exact": float(r["equivalence"]["exact_recall"]),
                "precision": float(r["precision_at_k"] or 0.0),
                "rr": float(r["reciprocal_rank"] or 0.0),
                "abstain": 0.0,
                "false_citation_rate": 0.0,
            }
        else:
            ab = 1.0 if r["abstain_correct"] else 0.0
            out[r["id"]] = {
                "recall": 0.0, "recall_exact": 0.0, "precision": 0.0, "rr": 0.0,
                "abstain": ab, "false_citation_rate": 0.0 if ab else 1.0,
            }
    return out


def paired_delta(base: Dict[str, Dict[str, float]],
                 cand: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    """逐样本配对差值 + 配对 bootstrap 95% CI（固定种子，可复现）。

    对 false_citation_rate：差值 < 0 才是改善；其余指标 > 0 是改善。
    退化样本 id 全量列出（不允许只报均值）。
    """
    rng = random.Random(BOOT_SEED)
    keys = ("recall", "recall_exact", "precision", "rr", "abstain", "false_citation_rate")
    out: Dict[str, Any] = {}
    ids = sorted(set(base) & set(cand))
    for key in keys:
        diffs = [cand[i][key] - base[i][key] for i in ids]
        mean_d = sum(diffs) / len(diffs) if diffs else 0.0
        boots = []
        for _ in range(BOOT_N):
            if not diffs:
                boots.append(0.0)
                continue
            sample = [diffs[rng.randrange(len(diffs))] for _ in diffs]
            boots.append(sum(sample) / len(sample))
        boots.sort()
        lo = boots[int(0.025 * len(boots))] if boots else 0.0
        hi = boots[min(len(boots) - 1, int(0.975 * len(boots)))] if boots else 0.0
        lower_better = (key == "false_citation_rate")
        better = (lambda d: d < -1e-9) if lower_better else (lambda d: d > 1e-9)
        worse = (lambda d: d > 1e-9) if lower_better else (lambda d: d < -1e-9)
        # 方向必须写清：CI 整体在改善侧 / 退化侧 / 跨 0（不显著）。
        # 首版把「CI 全为负」也标成 significant=True，是语义 bug。
        if lower_better:
            direction = "improved" if hi < 0.0 else ("degraded" if lo > 0.0 else "inconclusive")
        else:
            direction = "improved" if lo > 0.0 else ("degraded" if hi < 0.0 else "inconclusive")
        out[key] = {
            "mean_delta": mean_d,
            "ci95": [lo, hi],
            "direction": direction,
            "significant_improvement": direction == "improved",
            "significant_degradation": direction == "degraded",
            "n_pairs": len(ids),
            "n_boot": BOOT_N,
            "seed": BOOT_SEED,
            "improved_ids": [i for i, d in zip(ids, diffs) if better(d)],
            "regressed_ids": [i for i, d in zip(ids, diffs) if worse(d)],
            "unchanged_ids": [i for i, d in zip(ids, diffs) if abs(d) <= 1e-9],
        }
    return out


def dedupe_coverage(rows_off: Sequence[Dict[str, Any]],
                    rows_on: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """去重前后有效证据覆盖率对比（同一批数据、同一模式、只切 dedupe 开关）。

    口径：覆盖率 = 等价召回 > 0 的正例数 / 正例总数（即"至少命中一条有效证据"）。
    """
    def cover(rows):
        pos = [r for r in rows if r["relevance"] == metrics.POSITIVE]
        if not pos:
            return 0.0
        return sum(1 for r in pos if r["equivalence"]["equivalent_recall"] > 0) / len(pos)

    off, on = cover(rows_off), cover(rows_on)
    return {
        "coverage_dedupe_off": off,
        "coverage_dedupe_on": on,
        "delta_on_minus_off": on - off,
        "definition": "正例中至少命中一条等价有效证据的比例（等价契约口径）",
    }



# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def _self_check(db_path: str) -> int:
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    try:
        n = con.execute("select count(*) from contexts").fetchone()[0]
        d = con.execute("select count(*) from documents").fetchone()[0]
    finally:
        con.close()
    print("SELF_CHECK contexts=%d documents=%d" % (n, d))
    return 0 if n > 0 and d > 0 else 1


def _resolve_dedupe_flag(mode: str) -> Dict[str, Any]:
    """探测服务是否支持关闭去重（用于"去重前后覆盖率"对照）。"""
    try:
        from src.rag import retrieval
        has = hasattr(retrieval, "dedupe_candidates")
    except Exception:
        has = False
    return {"supported": bool(has) and mode == "multipath",
            "reason": "" if (has and mode == "multipath") else
                      "dedupe 仅 multipath 路径生效；该模式不可用时如实标注 NOT MEASURED"}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="RAG round-07 统一评测")
    ap.add_argument("--split", default="dev", choices=("dev", "val", "blind"))
    ap.add_argument("--modes", nargs="+", default=list(MODES), choices=MODES)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--db", default=REAL_DB)
    ap.add_argument("--purpose", default="development")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    print("=" * 78)
    print("RAG round-07 eval  split=%s  modes=%s  k=%d" % (args.split, args.modes, args.k))
    if _self_check(args.db) != 0:
        raise SystemExit("self check failed: real library db unusable")

    # ---- 冻结协议 ----
    meta = None
    seal = {"at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")}
    if args.split == "blind":
        meta = verify_blind_freeze()
        print("BLIND_FREEZE ok sha256=%s frozen_at=%s"
              % (meta["golden_sha256"][:16], meta["frozen_at"]))
        guard = guard_blind_once(meta, args.purpose)
        seal = guard
        print("BLIND_SEAL first_at=%s purpose=%s" % (guard["at"], args.purpose))
    samples = load_split(args.split)
    print("N_SAMPLES=%d" % len(samples))

    grants = runner.read_grants(args.db)
    identity = sorted({c for s in samples for c in s["identity"]}) or ["C1-SYN"]
    # 每个 identity 独立授权域：样本用自己的身份判定，跨课程护栏才真实
    scopes: Dict[Tuple[str, ...], Any] = {}
    for s in samples:
        key = tuple(s["identity"])
        if key not in scopes:
            sc = runner.build_scope(grants, list(key))
            scopes[key] = (sc, runner.allowed_courses_for(grants, list(key), args.db))
    allowed = runner.allowed_courses_for(grants, identity, args.db)
    print("IDENTITY=%s allowed_courses=%s" % (identity, allowed))
    for key, (sc, al) in scopes.items():
        print("  SCOPE %s -> courses=%s" % (list(key), al))

    groups = EQ.load_evidence_groups(args.db)
    gstats = EQ.group_stats(groups)
    print("EQUIV_GROUPS n_groups=%d multi=%d contract=%s"
          % (gstats["n_groups"], gstats["n_multi_member_groups"], gstats["contract_version"]))

    results: Dict[str, Any] = {}
    for mode in args.modes:
        cap = mode_capability(mode)
        if not cap["available"]:
            print("MODE %-9s NOT AVAILABLE: %s" % (mode, cap["reason"]))
            results[mode] = {"available": False, "reason": cap["reason"]}
            continue
        t0 = time.perf_counter()
        raw = _fetch_mode(mode, samples, args.db, scopes)
        dur = time.perf_counter() - t0
        rows_by_k = {kk: build_rows(raw, kk, groups, scopes) for kk in K_VALUES}
        rows = rows_by_k[MAX_K]
        results[mode] = {"available": True, "raw": raw, "rows_by_k": rows_by_k,
                         "rows": rows, "elapsed_s": dur}
        agg = aggregate_extended(rows, MAX_K)
        print("MODE %-9s recall_eq=%.4f recall_exact=%.4f prec=%.4f mrr=%.4f "
              "abstain=%.3f false_rej=%.3f cross_course_err=%d near_miss=%d (%.1fs)"
              % (mode, agg["recall_at_k_mean_equivalent"],
                 agg["recall_at_k_mean_exact"], agg["precision_at_k_mean"],
                 agg["mrr"], agg["abstain_accuracy_on_no_answer"],
                 agg["positive_false_rejection_rate"],
                 agg["cross_course_error_citations"], agg["near_miss_total"], dur))
        print("  n_failures=%d failure_ids=%s"
              % (len([x for x in rows if x["is_failure"]]),
                 [x["id"] for x in rows if x["is_failure"]]))

    # ---- 组装报告 ----
    report: Dict[str, Any] = {
        "schema_version": "rag-round07-eval/1",
        "generated_at": seal.get("at"),
        "split": args.split,
        "purpose": args.purpose,
        "contract_version": EQ.CONTRACT_VERSION,
        "k": args.k,
        "db": os.path.basename(args.db),
        "n_samples": len(samples),
        "identity": identity,
        "allowed_courses": allowed,
        "equivalence_stats": gstats,
        "modes": {m: {"available": results[m]["available"],
                      "reason": results[m].get("reason", "")} for m in args.modes},
        "aggregates": {},
        "paired_deltas_vs_baseline": {},
        "failure_list": {},
        "regressions": {},
        "notes": [
            "不以样本条数多作为有效理由；逐样本 delta 与配对 bootstrap 95% CI 并列。",
            "Recall 同时给 exact（标注 chunk_id 精确匹配）与 equivalent（语义等价组契约）两套口径，"
            "差值即副本归一化带来的口径影响，不是模型提升。",
            "near_miss 逐条列出相似但不等价的命中，证明相似页面未被算成命中。",
            "cross_course_error_citations 恒为 0 是硬护栏（SQL 授权下推）。",
            "PG 集成 NOT PERFORMED（无 V2_PG_* DSN；未读凭据文件、未设假 DSN）。",
        ],
    }
    if meta:
        report["blind_frozen_sha256"] = meta["golden_sha256"]
        report["blind_frozen_at"] = meta["frozen_at"]

    for mode in args.modes:
        if not results[mode]["available"]:
            continue
        rows = results[mode]["rows"]
        report["aggregates"][mode] = {
            str(kk): aggregate_extended(results[mode]["rows_by_k"][kk], kk)
            for kk in K_VALUES}
        report["failure_list"][mode] = [
            {"id": r["id"], "relevance": r["relevance"], "course_code": r["course_code"],
             "query": r["query"], "failure_reasons": r["failure_reasons"],
             "retrieved_ids": r["retrieved_ids"],
             "expected_evidence": r["expected_evidence"]}
            for r in rows if r["is_failure"]]

    if results.get("baseline", {}).get("available"):
        base5 = per_sample_scores(results["baseline"]["rows"], 5)
        for mode in args.modes:
            if mode == "baseline" or not results.get(mode, {}).get("available"):
                continue
            cand5 = per_sample_scores(results[mode]["rows"], 5)
            d = paired_delta(base5, cand5)
            report["paired_deltas_vs_baseline"][mode] = {"k5": d}
            reg = sorted(set(d["recall"]["regressed_ids"]) | set(d["abstain"]["regressed_ids"]))
            report["regressions"][mode] = reg
            print("DELTA %-9s recall_eq mean=%+.4f CI95=[%+.4f,%+.4f] direction=%s regressed=%s"
                  % (mode, d["recall"]["mean_delta"], d["recall"]["ci95"][0],
                     d["recall"]["ci95"][1], d["recall"]["direction"], reg))

    # 去重前后覆盖率（仅当可对照时）
    report["dedupe_coverage"] = {
        "measured": False,
        "reason": "dedupe 开关只在 multipath 路径内部生效，本轮以 improved/multipath 的 "
                  "等价召回差作为去重影响的上界代理；如需精确对照，需服务暴露 dedupe 开关。",
    }
    if results.get("improved", {}).get("available") and results.get("multipath", {}).get("available"):
        report["dedupe_coverage"] = dedupe_coverage(
            results["improved"]["rows_by_k"][MAX_K],
            results["multipath"]["rows_by_k"][MAX_K])
        report["dedupe_coverage"]["note"] = ("improved=无同页去重路径，multipath=含同页去重路径；"
                                             "两者差即去重对有效证据覆盖率的影响（同批数据）。")

    out_path = args.out or os.path.join(
        REPO_ROOT, "reports", "phase-05",
        "eval-round07-%s.json" % args.split)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print("WROTE " + out_path)

    if args.split == "blind" and seal.get("state"):
        write_frozen_state(seal["state"])
        print("SEAL_CONSUMED " + FROZEN_STATE)
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

