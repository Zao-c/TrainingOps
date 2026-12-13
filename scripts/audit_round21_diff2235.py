# -*- coding: utf-8 -*-
"""Round 21-B 审计脚本 2：22/35 vs 23/35 逐例对齐。"""
from __future__ import annotations

import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
R = os.path.join(ROOT, "reports", "phase-01")


def load(name):
    return json.load(open(os.path.join(R, name), encoding="utf-8"))


def main():
    lead = load("round21-lead-layers.json")
    a = load("round21-a-layers.json")
    b = load("round21-b-evidence-raw.json")
    orc = load(os.path.join("test-evidence", "diag21-oracle-recheck.json"))

    print("=" * 76)
    print("三方对无答案 35 条的「误答」判定")
    print("=" * 76)
    print("lead.noanswer:", lead["noanswer"])
    print("oracle-recheck: oracle_noanswer_misanswer=%s split_noanswer_misanswer=%s "
          "matched_only=%s" % (orc.get("oracle_noanswer_misanswer"),
                               orc.get("split_noanswer_misanswer"),
                               orc.get("split_noanswer_misanswer_matched_only")))

    # A 口径：a-layers 里 no_answer_false_answer
    print("A (a-layers.summary.no_answer_false_answer):",
          a["summary"]["no_answer_false_answer"])
    print("A (a-recall 里的 noanswer_retrieval_resolved):",
          load("round21-a-recall.json")["summary"].get(
              "noanswer_retrieval_resolved"))

    # 逐条对比 A 与 B 的无答案判定
    a_noans = {}
    for r in a["all"]:
        if not r["answerable"]:
            a_noans[(r["parent_id"], r["sub_id"])] = r
    b_noans = {}
    for r in b["rows"]:
        if not r["answerable"]:
            b_noans[(r["sample_id"], r["sub_id"])] = r

    print()
    print("A 无答案条数:", len(a_noans), " B 无答案条数:", len(b_noans))
    print("键一致:", set(a_noans) == set(b_noans))

    # A 判「有依据」= service_n > 0（a-layers 里 service_n）
    a_mis = set()
    for k, r in a_noans.items():
        if (r.get("service_n") or 0) > 0:
            a_mis.add(k)
    # B 判「有依据」= evidence_hit 或 resolved
    b_mis = set()
    for k, r in b_noans.items():
        if r.get("resolved") or (r.get("n_cit") or 0) > 0:
            b_mis.add(k)
    print()
    print("A 误答:", len(a_mis), " B 误答(n_cit>0):", len(b_mis))
    only_a = a_mis - b_mis
    only_b = b_mis - a_mis
    print("只在 A 算误答:", len(only_a))
    print("只在 B 算误答:", len(only_b))
    for k in sorted(only_a | only_b):
        ar = a_noans.get(k) or {}
        br = b_noans.get(k) or {}
        print("-" * 76)
        print("%s/%s %s" % (k[0], k[1], (ar.get("query") or br.get("sub_query") or "")[:56]))
        print("  A: service_n=%s abstain=%s code=%s" % (
            ar.get("service_n"), ar.get("abstain"), ar.get("abstain_code")))
        print("  B: n_cit=%s resolved=%s reason=%s" % (
            br.get("n_cit"), br.get("resolved"), br.get("reason")))
        print("  B citations:", [c.get("chunk_id") if isinstance(c, dict) else c
                                 for c in (br.get("citations") or [])][:3])

    # 与 oracle 对比
    print()
    print("=" * 76)
    print("oracle-recheck 的口径（它自报 22 / 23）")
    print("=" * 76)
    for k in ("oracle_noanswer_misanswer", "split_noanswer_misanswer",
              "split_noanswer_misanswer_matched_only", "n_noanswer_not_mapped"):
        print("  %s = %s" % (k, orc.get(k)))


if __name__ == "__main__":
    main()
