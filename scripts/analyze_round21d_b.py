# -*- coding: utf-8 -*-
"""Round 21-D / Agent B：五方案（A0-A4）答案真实性对照分析。

输入：reports/phase-05/round21d-b-arm-<ARM>.json（每方案一次真实 HTTP 采集）
输出：reports/phase-05/round21d-b-samples.json（全方案，含逐条 10 字段记录）
      reports/phase-05/round21d-b-metrics.json（8 指标 × 5 方案）
"""
from __future__ import annotations

import json
import os
import sys
import hashlib
from collections import Counter

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "scripts"))

import eval_round21d_b as E  # noqa: E402

ARMS = ["A0", "A1", "A2", "A3", "A4"]


def load_arm(arm):
    p = os.path.join(REPO, "reports", "phase-05", "round21d-b-arm-%s.json" % arm)
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


def load_candidates():
    p = os.path.join(REPO, "reports", "phase-05", "round21d-b-candidates.json")
    with open(p, encoding="utf-8") as fh:
        d = json.load(fh)
    return {x["query_id"]: x for x in d["subs"]}


def _arm_candidate_k(cfg):
    """该方案实际送进判据的候选数（= candidate_k）。"""
    return int(cfg.get("candidate_k") or 3)


def main():
    samples = E.load_dataset()
    con = E.db()
    cand_index = load_candidates()
    all_records = {}
    per_arm_metrics = {}
    try:
        for arm in ARMS:
            data = load_arm(arm)
            calls = data["calls"]
            ck = _arm_candidate_k(data["config"])
            ck_key = str(ck) if str(ck) in ("3", "5", "10") else "10"
            records = []
            i = 0
            for r in samples:
                for s in r["subs"]:
                    qid = "%s/%s" % (r["id"], s["sub_id"])
                    cand = cand_index.get(qid) or {}
                    per_k = cand.get("per_k") or {}
                    ck_data = per_k.get(ck_key) or {}
                    svc = {"candidate_ids": ck_data.get("candidate_ids"),
                           "n_candidates": ck_data.get("n_candidates"),
                           "candidate_k": ck_data.get("candidate_k"),
                           "answer_citation_k": ck_data.get("answer_citation_k")}
                    rec = E.build_record(r, s, calls[i], svc, con)
                    rec["arm"] = arm
                    rec["arm_config"] = data["config"]
                    rec["candidate_ids"] = ck_data.get("candidate_ids")
                    rec["service_candidate_k"] = ck
                    rec["service_n_candidates"] = ck_data.get("n_candidates")
                    rec["service_citation_ids"] = ck_data.get("citation_ids")
                    records.append(rec)
                    i += 1
            assert i == len(calls), (i, len(calls))
            all_records[arm] = records
            m = E.compute_metrics(records)
            agreed = [x for x in records if x.get("review_agree") is not None]
            n_agree = sum(1 for x in agreed if x["review_agree"])
            per_arm_metrics[arm] = {
                "config": data["config"],
                "n_calls": data["n_calls"],
                "n_failed": data["n_failed"],
                "metrics": m,
                "failure_type_counts": dict(Counter(x["failure_type"] for x in records)),
                "failure_type_counts_answerable": dict(Counter(
                    x["failure_type"] for x in records if x["expected_answerable"])),
                "failure_type_counts_no_answer": dict(Counter(
                    x["failure_type"] for x in records if not x["expected_answerable"])),
                "review_consistency": {
                    "n_compared": len(agreed), "n_agree": n_agree,
                    "agreement_rate": round(n_agree / float(len(agreed)), 4) if agreed else 0.0,
                    "n_disagreement": len(agreed) - n_agree,
                    "disagreement_ids": [x["query_id"] for x in agreed if not x["review_agree"]],
                },
            }
            print("[%s] done: %d records" % (arm, len(records)), flush=True)
    finally:
        con.close()

    sha = hashlib.sha256(open(E.DATASET, "rb").read()).hexdigest()
    payload = {
        "schema_version": "round21d-b-samples/2",
        "generated_at": E.datetime.now(E.timezone(E.timedelta(hours=8))).isoformat(timespec="seconds"),
        "dataset": os.path.relpath(E.DATASET, REPO),
        "dataset_sha256": sha,
        "n_records_per_arm": len(all_records["A0"]),
        "n_answerable": E.N_ANSWERABLE,
        "n_no_answer": E.N_NO_ANSWER,
        "arms": per_arm_metrics,
        "records": all_records,
    }
    with open(E.OUT_SAMPLES, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    with open(E.OUT_METRICS, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"arms": per_arm_metrics, "dataset_sha256": sha},
                  fh, ensure_ascii=False, indent=1)

    print()
    print("=" * 100)
    hdr = "%-36s" % "指标"
    for a in ARMS:
        hdr += "%-14s" % a
    print(hdr)
    print("=" * 100)
    names = ["raw_candidate_recall", "selected_evidence_recall",
             "supported_citation_rate", "end_to_end_answer_correctness",
             "unsupported_answer_rate", "false_abstention_rate"]
    for n in names:
        line = "%-36s" % n
        for a in ARMS:
            m = per_arm_metrics[a]["metrics"][n]
            line += "%-14s" % ("%s (%s/%s)" % (m["value"], m["numerator"], m["denominator"]))
        print(line)
    line = "%-36s" % "avg_cit_over_answerable(69)"
    for a in ARMS:
        line += "%-14s" % per_arm_metrics[a]["metrics"]["average_citations_per_answer"]["avg_cit_over_answerable"]
    print(line)
    line = "%-36s" % "avg_cit_over_all(104)"
    for a in ARMS:
        line += "%-14s" % per_arm_metrics[a]["metrics"]["average_citations_per_answer"]["avg_cit_over_all"]
    print(line)
    line = "%-36s" % "latency P50/P95(ms)"
    for a in ARMS:
        lt = per_arm_metrics[a]["metrics"]["end_to_end_latency"]
        line += "%-14s" % ("%s/%s" % (lt["p50_ms"], lt["p95_ms"]))
    print(line)
    print()
    for a in ARMS:
        print("[%s] failure_type 全部: %s" % (a, per_arm_metrics[a]["failure_type_counts"]))
        print("     一致率 %s" % per_arm_metrics[a]["review_consistency"]["agreement_rate"])
    print()
    print("WROTE %s" % E.OUT_SAMPLES)
    print("WROTE %s" % E.OUT_METRICS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())