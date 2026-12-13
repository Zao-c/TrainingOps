# -*- coding: utf-8 -*-
"""Round 21-B 审计脚本 1：41/69 vs 37/69 逐例对齐。

数据源（只读）：
  reports/phase-01/round21-lead-layers.json      Lead 五层归因（answerable.hit=41）
  reports/phase-01/round21-a-layers.json         A 的分层（OK_top3=37）
  reports/phase-01/round21-b-evidence-raw.json   B 直调检索层的 citations
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
R = os.path.join(ROOT, "reports", "phase-01")


def load(name):
    return json.load(open(os.path.join(R, name), encoding="utf-8"))


def key_of(sample_id, sub_id):
    return (str(sample_id), str(sub_id))


def main():
    lead = load("round21-lead-layers.json")
    a = load("round21-a-layers.json")
    b = load("round21-b-evidence-raw.json")

    print("=" * 78)
    print("Step 1: 三方对 104 子问题的键空间")
    print("=" * 78)
    print("lead:", lead["n_subs"], " answerable:", lead["n_answerable"])
    print("a.all:", len(a["all"]))
    print("b.rows:", len(b["rows"]))
    print()
    print("lead.answerable 内容:", json.dumps(
        {k: v for k, v in lead["answerable"].items() if not isinstance(v, list)},
        ensure_ascii=False))
    print("lead.noanswer 内容:", json.dumps(
        {k: v for k, v in lead["noanswer"].items() if not isinstance(v, list)},
        ensure_ascii=False))

    # A 的判定：service_rank <= 3
    a_hit = set()
    a_all = {}
    for r in a["all"]:
        k = key_of(r["parent_id"], r["sub_id"])
        a_all[k] = r
        if r["answerable"] and r.get("service_rank") and r["service_rank"] <= 3:
            a_hit.add(k)
    print()
    print("A top3 命中:", len(a_hit))

    # B 的判定：evidence_hit（GT chunk_id 在 citations 里）
    b_hit = set()
    b_all = {}
    for r in b["rows"]:
        k = key_of(r["sample_id"], r["sub_id"])
        b_all[k] = r
        if r["answerable"] and r.get("evidence_hit"):
            b_hit.add(k)
    print("B evidence_hit:", len(b_hit))

    print()
    print("=" * 78)
    print("Step 2: 差集分析")
    print("=" * 78)
    only_b = b_hit - a_hit
    only_a = a_hit - b_hit
    print("B 算命中但 A 没算命中（关键差集）:", len(only_b))
    print("A 算命中但 B 没算命中:", len(only_a))
    print()
    diff_rows = []
    for k in sorted(only_b):
        br = b_all[k]
        ar = a_all.get(k) or {}
        # 取 GT 与 citations
        gt = (br.get("expected") or [""])[0] if isinstance(br.get("expected"), list) \
            else br.get("expected")
        cits = [c.get("chunk_id") if isinstance(c, dict) else c
                for c in (br.get("citations") or [])]
        # 判断是否同文档不同 unit
        gt_doc = gt.split("-")[1] if gt and gt.count("-") >= 2 else ""
        same_doc = [c for c in cits if c and gt_doc and c.split("-")[1] == gt_doc]
        diff_rows.append({
            "sample_id": br["sample_id"], "sub_id": br["sub_id"],
            "query": br["sub_query"], "gt": gt,
            "gt_unit": ar.get("evidence_unit_index"),
            "b_citations": cits, "b_n_cit": br.get("n_cit"),
            "a_service_rank": ar.get("service_rank"),
            "a_fts_rank": ar.get("fts_rank"),
            "a_abstain": ar.get("abstain"),
            "same_doc_cits": same_doc,
            "same_doc_other_unit": bool(same_doc and gt not in same_doc),
        })
        print("-" * 78)
        print("%s/%s  %s" % (br["sample_id"], br["sub_id"], br["sub_query"][:52]))
        print("  GT      : %s (unit=%s)" % (gt, ar.get("evidence_unit_index")))
        print("  B citations(%s): %s" % (br.get("n_cit"), cits[:4]))
        print("  A service_rank=%s fts_rank=%s abstain=%s" % (
            ar.get("service_rank"), ar.get("fts_rank"), ar.get("abstain")))
        print("  同文档其他 unit: %s" % (same_doc,))
        print("  B.assess=%s reason=%s resolved=%s" % (
            json.dumps(br.get("assess"), ensure_ascii=False)[:100],
            br.get("reason"), br.get("resolved")))

    out = {
        "n_answerable": 69,
        "a_top3_hit": len(a_hit),
        "b_evidence_hit": len(b_hit),
        "only_in_b": len(only_b),
        "only_in_a": len(only_a),
        "diff_rows": diff_rows,
    }
    outp = os.path.join(R, "round21b-a-diff-41-vs-37.json")
    json.dump(out, open(outp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print()
    print("写入:", outp)


if __name__ == "__main__":
    main()
