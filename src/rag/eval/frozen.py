# -*- coding: utf-8 -*-
"""评测集冻结协议 + 逐样本 A/B 差分（Phase-03 / RAG-QUALITY-GATE-05）。

本模块只做三件事，**不改既有指标口径**（metrics.py 一行未改）：

1) 冻结协议（freeze）
   * 数据集必须带 frozen: true 与 frozen_at（首次评测时间）；
   * split=test 样本在开发阶段一律不可见：select_split(samples, "dev")
     永远不返回 test 行；select_split(samples, "test") 必须显式带
     purpose="final_evaluation"，否则抛 FrozenTestSetError；
   * 一次性封印：首次跑 test 时写入 .frozen_state.json，之后同一数据集
     指纹再跑会抛 FrozenTestSetError —— test 集只能评测一次。

2) 同口径逐样本 A/B 差分（diff）
   * 输入是 runner.run_evaluation() 的两次结果（baseline / candidate），
     同一授权、同一库、同一 K —— 差分函数自己核验这三件事，不一致直接报错；
   * 逐样本 delta_class in {improved, unchanged, regressed, unresolved,
     structural}，并给出可复核的原因；
   * 回归样本必须逐条出现在 regressions 里（不允许只报平均值）。

3) 数据质量审计（audit）
   * 回查 expected_evidence 是否为真实 REAL-<doc_id>-<unit_index> 且
     contexts 行存在、sensitive_status=SAFE、extract_status=indexed、课程一致；
   * 答案泄漏检查：query 不得直接抄证据正文（bigram 重合度上限）。

边界：本模块不 import 任何业务写路径，只读真实库（mode=ro），不读 .env /
凭据文件，不发网络请求，不装新依赖。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import metrics

FROZEN_SCHEMA = "rag-eval-frozen/1"
FROZEN_STATE_FILENAME = ".frozen_state.json"
FROZEN_KEYS = ("frozen", "frozen_at", "schema_version", "golden_sha256", "n_samples",
               "n_dev", "n_test", "splits", "frozen_by")
REQUIRED_SAMPLE_KEYS = ("id", "query", "category", "course_code", "identity",
                        "expected_evidence", "relevance", "split",
                        "provenance_note")
VALID_SPLITS = ("dev", "test")
DEV = "dev"
TEST = "test"
FINAL_PURPOSE = "final_evaluation"

CHUNK_PREFIX = "REAL-"
CHUNK_ID_RE = re.compile(r"^REAL-(?P<doc>doc_[0-9a-f]+)-(?P<unit>[0-9]+)$")

# delta 分类（逐样本，不接受只报均值）
IMPROVED = "improved"
UNCHANGED = "unchanged"
REGRESSED = "regressed"
UNRESOLVED = "unresolved"
STRUCTURAL = "structural"
DELTA_CLASSES = (IMPROVED, UNCHANGED, REGRESSED, UNRESOLVED, STRUCTURAL)


class FrozenTestSetError(RuntimeError):
    """违反冻结协议（开发期偷看 test / test 重复评测 / frozen 元数据缺失）。"""


class ABContractError(ValueError):
    """两份评测结果不可比（K / 库 / 授权 / 样本集合不一致）。"""


# ---------------------------------------------------------------------------
# 数据集加载（在 runner.load_dataset 之上追加 phase-03 字段校验）
# ---------------------------------------------------------------------------
def load_frozen_dataset(path: str,
                        *, require_frozen: bool = True) -> List[Dict[str, Any]]:
    """加载并校验带冻结元数据的 JSONL（每行一条样本）。"""
    samples: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            s = json.loads(line)
            for key in REQUIRED_SAMPLE_KEYS:
                if key not in s:
                    raise ValueError("%s:%d missing field %s" % (path, lineno, key))
            if s["split"] not in VALID_SPLITS:
                raise ValueError("%s:%d bad split %r" % (path, lineno, s["split"]))
            if require_frozen:
                if s.get("frozen") is not True:
                    raise ValueError("%s:%d sample is not frozen:true (freeze protocol)"
                                     % (path, lineno))
                if not s.get("frozen_at"):
                    raise ValueError("%s:%d sample missing frozen_at" % (path, lineno))
            if s["relevance"] not in metrics.VALID_RELEVANCE:
                raise ValueError("%s:%d bad relevance %r"
                                 % (path, lineno, s["relevance"]))
            if s["relevance"] == metrics.POSITIVE and not s["expected_evidence"]:
                raise ValueError("%s:%d positive sample has no evidence"
                                 % (path, lineno))
            if s["relevance"] in metrics.NO_ANSWER_LABELS and s["expected_evidence"]:
                raise ValueError("%s:%d no-answer sample must have empty evidence"
                                 % (path, lineno))
            for cid in s["expected_evidence"]:
                if not CHUNK_ID_RE.match(str(cid)):
                    raise ValueError("%s:%d bad chunk_id %r (want REAL-<doc_id>-<unit>)"
                                     % (path, lineno, cid))
            samples.append(s)
    ids = [s["id"] for s in samples]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate sample ids in " + path)
    return samples


def dataset_sha256(path: str) -> str:
    """数据集内容指纹（冻结证据；不改文件即可验同一份数据）。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 冻结协议
# ---------------------------------------------------------------------------
def split_counts(samples: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    out = {DEV: 0, TEST: 0}
    for s in samples:
        out[str(s["split"])] = out.get(str(s["split"]), 0) + 1
    return out


def select_split(samples: Sequence[Mapping[str, Any]], split: str,
                 *, purpose: Optional[str] = None) -> List[Dict[str, Any]]:
    """按 split 选样本；test 只能用于 final_evaluation。

    这是冻结协议的执行点：开发调参的人调用 select_split(..., "test")
    会拿到 FrozenTestSetError 而不是数据。
    """
    if split not in (DEV, TEST, "all"):
        raise ValueError("split must be dev|test|all, got %r" % (split,))
    if split == TEST and purpose != FINAL_PURPOSE:
        raise FrozenTestSetError(
            "split=test is frozen: development use is forbidden; pass "
            "purpose=%r only for the one-shot final evaluation" % FINAL_PURPOSE)
    if split == "all":
        if purpose != FINAL_PURPOSE:
            raise FrozenTestSetError(
                "--split all includes the frozen test set; only allowed for the "
                "one-shot final evaluation (purpose=%r)" % FINAL_PURPOSE)
        return [dict(s) for s in samples]
    return [dict(s) for s in samples if s["split"] == split]


def derive_frozen_meta(samples: Sequence[Mapping[str, Any]], path: str,
                       *, frozen_at: str, frozen_by: str) -> Dict[str, Any]:
    """由数据集本身推导冻结元数据（不手填统计值，避免与内容不一致）。"""
    counts = split_counts(samples)
    return {
        "frozen": True,
        "frozen_at": str(frozen_at),
        "schema_version": FROZEN_SCHEMA,
        "golden_sha256": dataset_sha256(path),
        "n_samples": len(samples),
        "n_dev": counts.get(DEV, 0),
        "n_test": counts.get(TEST, 0),
        "splits": dict(counts),
        "frozen_by": str(frozen_by),
    }


def verify_frozen_meta(samples: Sequence[Mapping[str, Any]], meta: Mapping[str, Any],
                       path: str) -> None:
    """元数据必须与数据集内容一致（sha256/条数/split 分布），否则报错。"""
    if not meta.get("frozen"):
        raise FrozenTestSetError("dataset meta is not frozen:true")
    if not meta.get("frozen_at"):
        raise FrozenTestSetError("dataset meta missing frozen_at (first eval time)")
    sha = dataset_sha256(path)
    if meta.get("golden_sha256") != sha:
        raise FrozenTestSetError(
            "dataset sha256 mismatch: meta=%s actual=%s (dataset changed after freeze)"
            % (meta.get("golden_sha256"), sha))
    counts = split_counts(samples)
    if int(meta.get("n_samples", -1)) != len(samples):
        raise FrozenTestSetError("n_samples mismatch: meta=%r actual=%d"
                                 % (meta.get("n_samples"), len(samples)))
    for key, split in (("n_dev", DEV), ("n_test", TEST)):
        if int(meta.get(key, -1)) != counts.get(split, 0):
            raise FrozenTestSetError("%s mismatch: meta=%r actual=%d"
                                     % (key, meta.get(key), counts.get(split, 0)))


def _state_path(golden_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(golden_path)),
                        FROZEN_STATE_FILENAME)


def load_frozen_state(golden_path: str) -> Dict[str, Any]:
    p = _state_path(golden_path)
    if not os.path.exists(p):
        return {"schema_version": FROZEN_SCHEMA, "evaluations": {}}
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh)


def guard_test_once(golden_path: str, *, sha256: str, at: str,
                    mode: str, record: bool = True,
                    state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """一次性封印：同一数据集指纹 + 同一 mode 只允许跑一次 test。

    * record=False 时只检查不写盘（干跑，用于单测与 --dry-run）；
    * 已存在同一 (sha256, mode) 的 test 记录 -> FrozenTestSetError；
    * 不同 mode 各允许一次（baseline 与 candidate 是同一轮最终评测的两侧），
      但同 mode 复跑必须被拒绝，防止「跑几次挑最好的」。
    """
    st = dict(state) if state is not None else load_frozen_state(golden_path)
    evals = dict(st.get("evaluations") or {})
    runs = list(evals.get(sha256) or [])
    for r in runs:
        if r.get("mode") == mode and r.get("split") in (TEST, "all"):
            raise FrozenTestSetError(
                "frozen test set already evaluated once with mode=%r at %s; "
                "one-shot discipline forbids re-running it (dataset sha256=%s)"
                % (mode, r.get("at"), sha256))
    entry = {"mode": str(mode), "split": TEST, "at": str(at),
             "golden_sha256": sha256}
    if record:
        runs.append(entry)
        evals[sha256] = runs
        st["evaluations"] = evals
        st["schema_version"] = FROZEN_SCHEMA
        if state is not None:
            # 调用方传入的 state 必须**原地**看到本次记录，否则同一进程内
            # 连续两次 guard 会各自读到旧 state，一次性封印形同虚设。
            state.clear()
            state.update(st)
        p = _state_path(golden_path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False, indent=1, sort_keys=True)
    return entry


# ---------------------------------------------------------------------------
# 逐样本 A/B 差分（同口径强制）
# ---------------------------------------------------------------------------
def _check_comparable(baseline: Mapping[str, Any],
                      candidate: Mapping[str, Any]) -> None:
    if baseline.get("k") != candidate.get("k"):
        raise ABContractError("k mismatch: baseline=%r candidate=%r"
                              % (baseline.get("k"), candidate.get("k")))
    if str(baseline.get("db_path")) != str(candidate.get("db_path")):
        raise ABContractError("db_path mismatch: %r vs %r"
                              % (baseline.get("db_path"), candidate.get("db_path")))
    if baseline.get("mode") == candidate.get("mode"):
        raise ABContractError("baseline and candidate must use different modes")


def _identity_of(row: Mapping[str, Any]) -> tuple:
    return tuple(str(x) for x in (row.get("identity") or []))


def _positive_quality(row: Mapping[str, Any]) -> tuple:
    """正例质量向量：Recall -> MRR -> 相关命中数（越大越好，字典序比较）。"""
    rec = row.get("recall_at_k")
    rec = 0.0 if rec is None else float(rec)
    rr = row.get("reciprocal_rank")
    rr = 0.0 if rr is None else float(rr)
    return (round(rec, 9), round(rr, 9), int(row.get("relevant_hits") or 0))


def _classify_positive(bref: Mapping[str, Any],
                       cand: Mapping[str, Any]) -> tuple:
    """正例：按质量向量判定 improve / unchanged / regressed。"""
    b = _positive_quality(bref)
    c = _positive_quality(cand)
    if c > b:
        return IMPROVED, "recall/mrr improved: %s -> %s" % (b[0], c[0])
    if c < b:
        return REGRESSED, "recall/mrr dropped: %s -> %s" % (b[0], c[0])
    return UNCHANGED, "identical recall/mrr (%s)" % (b[0],)


def _classify_no_answer(bref: Mapping[str, Any],
                        cand: Mapping[str, Any]) -> tuple:
    """负例/无答案：拒答是唯一正确行为。"""
    b_ok = bool(bref.get("abstain_correct"))
    c_ok = bool(cand.get("abstain_correct"))
    if c_ok and not b_ok:
        return IMPROVED, ("abstain fixed: returned %d -> 0"
                          % int(bref.get("n_retrieved") or 0))
    if b_ok and not c_ok:
        return REGRESSED, ("abstain lost: returned 0 -> %d"
                           % int(cand.get("n_retrieved") or 0))
    if not b_ok and not c_ok:
        return UNRESOLVED, ("still citing on an unanswerable query (%d -> %d)"
                            % (int(bref.get("n_retrieved") or 0),
                               int(cand.get("n_retrieved") or 0)))
    return UNCHANGED, "both abstained correctly"


def _classify(row_b: Mapping[str, Any], row_c: Mapping[str, Any]) -> tuple:
    if row_b.get("relevance") != row_c.get("relevance"):
        return STRUCTURAL, ("relevance label changed %r -> %r"
                            % (row_b.get("relevance"), row_c.get("relevance")))
    if _identity_of(row_b) != _identity_of(row_c):
        return STRUCTURAL, "identity changed (authorization differs, not comparable)"
    b_cc = int(row_b.get("cross_course_error_citations") or 0)
    c_cc = int(row_c.get("cross_course_error_citations") or 0)
    if c_cc > b_cc:
        return REGRESSED, "cross-course error citations rose %d -> %d" % (b_cc, c_cc)
    if row_b.get("relevance") == metrics.POSITIVE:
        return _classify_positive(row_b, row_c)
    return _classify_no_answer(row_b, row_c)


def diff_results(baseline: Mapping[str, Any],
                 candidate: Mapping[str, Any]) -> Dict[str, Any]:
    """同口径逐样本 A/B 差分（不修改输入，不读库）。"""
    _check_comparable(baseline, candidate)
    b_rows = {r["id"]: r for r in baseline.get("per_sample") or []}
    c_rows = {r["id"]: r for r in candidate.get("per_sample") or []}
    if set(b_rows) != set(c_rows):
        only_b = sorted(set(b_rows) - set(c_rows))
        only_c = sorted(set(c_rows) - set(b_rows))
        raise ABContractError("sample set mismatch: only_baseline=%s only_candidate=%s"
                              % (only_b, only_c))

    per_sample: List[Dict[str, Any]] = []
    counts = {k: 0 for k in DELTA_CLASSES}
    regressions: List[Dict[str, Any]] = []
    improvements: List[Dict[str, Any]] = []
    for sid in [r["id"] for r in baseline["per_sample"]]:
        b, c = b_rows[sid], c_rows[sid]
        cls, why = _classify(b, c)
        counts[cls] = counts.get(cls, 0) + 1
        b_quality = _positive_quality(b) if b.get("relevance") == metrics.POSITIVE else None
        c_quality = _positive_quality(c) if c.get("relevance") == metrics.POSITIVE else None
        entry = {
            "id": sid,
            "query": b.get("query"),
            "category": b.get("category"),
            "split": b.get("split"),
            "course_code": b.get("course_code"),
            "relevance": b.get("relevance"),
            "expected_evidence": list(b.get("expected_evidence") or []),
            "delta_class": cls,
            "attribution": why,
            "baseline": {
                "retrieved_ids": list(b.get("retrieved_ids") or []),
                "n_retrieved": int(b.get("n_retrieved") or 0),
                "recall_at_k": b.get("recall_at_k"),
                "reciprocal_rank": b.get("reciprocal_rank"),
                "precision_at_k": b.get("precision_at_k"),
                "irrelevant_citations": int(b.get("irrelevant_citations") or 0),
                "abstained": b.get("abstain_correct") is True,
                "cross_course_error_citations":
                    int(b.get("cross_course_error_citations") or 0),
                "quality": list(b_quality) if b_quality else None,
            },
            "candidate": {
                "retrieved_ids": list(c.get("retrieved_ids") or []),
                "n_retrieved": int(c.get("n_retrieved") or 0),
                "recall_at_k": c.get("recall_at_k"),
                "reciprocal_rank": c.get("reciprocal_rank"),
                "precision_at_k": c.get("precision_at_k"),
                "irrelevant_citations": int(c.get("irrelevant_citations") or 0),
                "abstained": c.get("abstain_correct") is True,
                "cross_course_error_citations":
                    int(c.get("cross_course_error_citations") or 0),
                "quality": list(c_quality) if c_quality else None,
            },
        }
        if b.get("recall_at_k") is not None and c.get("recall_at_k") is not None:
            entry["delta_recall"] = round(float(c["recall_at_k"]) - float(b["recall_at_k"]), 9)
        else:
            entry["delta_recall"] = None
        per_sample.append(entry)
        if cls == REGRESSED:
            regressions.append(entry)
        elif cls == IMPROVED:
            improvements.append(entry)

    bm = baseline.get("metrics") or {}
    cm = candidate.get("metrics") or {}
    metric_keys = ("recall_at_k_mean", "precision_at_k_mean", "mrr",
                   "positive_full_recall_rate", "irrelevant_citation_rate_micro",
                   "irrelevant_citation_rate_macro",
                   "cross_course_error_citations_total",
                   "course_mismatch_citations_total",
                   "abstain_accuracy_on_no_answer",
                   "false_citation_rate_on_no_answer",
                   "latency_ms_mean", "latency_ms_p50", "latency_ms_p95",
                   "n_failures", "n_samples")
    metric_delta = {}
    for key in metric_keys:
        bv, cv = bm.get(key), cm.get(key)
        if isinstance(bv, (int, float)) and isinstance(cv, (int, float)):
            metric_delta[key] = {"baseline": bv, "candidate": cv,
                                 "delta": round(float(cv) - float(bv), 9)}
    return {
        "schema_version": FROZEN_SCHEMA,
        "k": baseline.get("k"),
        "db_path": baseline.get("db_path"),
        "baseline_mode": baseline.get("mode"),
        "candidate_mode": candidate.get("mode"),
        "baseline_query_fn": baseline.get("query_fn"),
        "candidate_query_fn": candidate.get("query_fn"),
        "n_samples": len(per_sample),
        "delta_counts": counts,
        "metric_delta": metric_delta,
        "per_sample": per_sample,
        "regressions": regressions,
        "improvements": improvements,
        "unresolved": [e for e in per_sample if e["delta_class"] == UNRESOLVED],
    }


def gate_verdict(diff: Mapping[str, Any]) -> Dict[str, Any]:
    """灰度门槛判定（只看真实差分，不预设结论）。

    规则（与 task-12 的门槛一致，写死在代码里便于复核）：
      1) 相关性不得下降：recall/precision/mrr 均值均不低于 baseline；
      2) 无关引用率与跨课程错误引用不得上升；
      3) 无答案误引用率不得上升、拒答率不得下降；
      4) 不允许出现「正例退化且未归因」的样本。
    任一条不满足 -> passed=False，并列出失败原因（保持 baseline 默认）。
    """
    md = diff.get("metric_delta") or {}
    reasons: List[str] = []

    def val(key: str) -> tuple:
        d = md.get(key) or {}
        return d.get("baseline"), d.get("candidate"), d.get("delta")

    for key in ("recall_at_k_mean", "precision_at_k_mean", "mrr",
                "positive_full_recall_rate"):
        b, c, dlt = val(key)
        if b is not None and c is not None and dlt is not None and dlt < -1e-9:
            reasons.append("relevance regressed: %s %.4f -> %.4f" % (key, b, c))

    for key in ("irrelevant_citation_rate_micro", "irrelevant_citation_rate_macro",
                "cross_course_error_citations_total",
                "false_citation_rate_on_no_answer"):
        b, c, dlt = val(key)
        if b is not None and c is not None and dlt is not None and dlt > 1e-9:
            reasons.append("safety/noise regressed: %s %s -> %s" % (key, b, c))

    b_abs, c_abs, d_abs = val("abstain_accuracy_on_no_answer")
    if b_abs is not None and c_abs is not None and d_abs is not None and d_abs < -1e-9:
        reasons.append("abstain accuracy dropped: %.4f -> %.4f" % (b_abs, c_abs))

    unexplained = [r["id"] for r in (diff.get("regressions") or [])
                   if not str(r.get("attribution") or "").strip()]
    if unexplained:
        reasons.append("regressions without attribution: %s" % ",".join(unexplained))

    return {"passed": not reasons, "reasons": reasons,
            "counts": dict(diff.get("delta_counts") or {})}


# ---------------------------------------------------------------------------
# 数据集审计（真实库回查；只读）
# ---------------------------------------------------------------------------
def _connect_ro(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _normalize(text: Any) -> str:
    """只保留字母数字与 CJK 字符（去掉标点/空白），用于 bigram 比对。"""
    return "".join(ch for ch in str(text or "") if ch.isalnum())


def _bigram_set(text: Any) -> set:
    t = _normalize(text)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def leak_ratio(query: str, evidence_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """query 与证据正文的 bigram 重合度（答案泄漏的保守代理指标）。"""
    qb = _bigram_set(query)
    if not qb:
        return {"ratio": 0.0, "shared_bigrams": 0}
    best = 0.0
    shared_best = 0
    for row in evidence_rows:
        eb = _bigram_set(row.get("body") or "")
        if not eb:
            continue
        shared = len(qb & eb)
        ratio = shared / float(len(qb))
        if ratio > best:
            best, shared_best = ratio, shared
    return {"ratio": round(best, 6), "shared_bigrams": shared_best}


def audit_dataset(samples: Sequence[Mapping[str, Any]], db_path: str,
                  *, leak_threshold: float = 0.60) -> Dict[str, Any]:
    """逐条回查证据真伪 + 答案泄漏 + 覆盖度（纯只读）。"""
    con = _connect_ro(db_path)
    rows: List[Dict[str, Any]] = []
    problems: List[Dict[str, Any]] = []
    try:
        for s in samples:
            issues: List[str] = []
            evidence_rows: List[Dict[str, Any]] = []
            for cid in s.get("expected_evidence") or []:
                m = CHUNK_ID_RE.match(str(cid))
                if not m:
                    issues.append("bad chunk id: %s" % cid)
                    continue
                doc_id, unit = m.group("doc"), int(m.group("unit"))
                r = con.execute(
                    "select c.heading, c.body_text, d.course_code,"
                    " d.sensitive_status, d.extract_status"
                    " from contexts c join documents d on d.doc_id=c.doc_id"
                    " where c.doc_id=? and c.unit_index=?",
                    (doc_id, unit)).fetchone()
                if r is None:
                    issues.append("evidence row missing in contexts: " + str(cid))
                    continue
                if r["sensitive_status"] != "SAFE":
                    issues.append("evidence not SAFE: %s (%s)"
                                  % (cid, r["sensitive_status"]))
                if r["extract_status"] != "indexed":
                    issues.append("evidence not indexed: %s (%s)"
                                  % (cid, r["extract_status"]))
                if str(r["course_code"]) != str(s.get("course_code")):
                    issues.append("evidence course mismatch: %s (%s != %s)"
                                  % (cid, r["course_code"], s.get("course_code")))
                evidence_rows.append({
                    "chunk_id": cid, "doc_id": doc_id, "unit_index": unit,
                    "course_code": r["course_code"],
                    "sensitive_status": r["sensitive_status"],
                    "extract_status": r["extract_status"],
                    "heading": (r["heading"] or "")[:120],
                    "body": r["body_text"] or "",
                    "body_len": len(r["body_text"] or ""),
                })
            leak = leak_ratio(str(s.get("query") or ""), evidence_rows)
            if leak["ratio"] >= leak_threshold:
                issues.append("possible answer leak: %.2f of evidence text appears "
                              "verbatim in query" % leak["ratio"])
            if not (s.get("provenance_note") or "").strip():
                issues.append("empty provenance_note")
            if issues:
                problems.append({"id": s.get("id"), "issues": issues})
            rows.append({
                "id": s.get("id"),
                "split": s.get("split"),
                "category": s.get("category"),
                "course_code": s.get("course_code"),
                "relevance": s.get("relevance"),
                "identity": list(s.get("identity") or []),
                "n_evidence": len(s.get("expected_evidence") or []),
                "evidence_verified": not any(
                    ("evidence" in i or "chunk id" in i) for i in issues),
                "evidence": [{k: v for k, v in e.items() if k != "body"}
                             for e in evidence_rows],
                "leak_ratio": leak["ratio"],
                "issues": issues,
            })
    finally:
        con.close()

    by_course: Dict[str, int] = {}
    by_category: Dict[str, int] = {}
    by_relevance: Dict[str, int] = {}
    by_split: Dict[str, int] = {}
    for s in samples:
        by_course[str(s["course_code"])] = by_course.get(str(s["course_code"]), 0) + 1
        by_category[str(s["category"])] = by_category.get(str(s["category"]), 0) + 1
        by_relevance[str(s["relevance"])] = by_relevance.get(str(s["relevance"]), 0) + 1
        by_split[str(s["split"])] = by_split.get(str(s["split"]), 0) + 1
    return {
        "n_samples": len(samples),
        "by_course": by_course,
        "by_category": by_category,
        "by_relevance": by_relevance,
        "by_split": by_split,
        "leak_threshold": leak_threshold,
        "max_leak_ratio": max([r["leak_ratio"] for r in rows], default=0.0),
        "n_problem_samples": len(problems),
        "problems": problems,
        "rows": rows,
    }


__all__ = [
    "FROZEN_SCHEMA", "FROZEN_STATE_FILENAME", "DEV", "TEST", "FINAL_PURPOSE",
    "IMPROVED", "UNCHANGED", "REGRESSED", "UNRESOLVED", "STRUCTURAL",
    "DELTA_CLASSES", "FrozenTestSetError", "ABContractError",
    "load_frozen_dataset", "dataset_sha256", "split_counts", "select_split",
    "derive_frozen_meta", "verify_frozen_meta", "guard_test_once",
    "load_frozen_state", "diff_results", "gate_verdict", "audit_dataset",
    "leak_ratio",
]
