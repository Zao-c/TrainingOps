# -*- coding: utf-8 -*-
"""Round 21-G / Lead：身份口径污染范围量化 + 修正后指标。

发现：eval_round21e_answers_v2.py 对全部样本硬编码 demo-student-a（C1-SYN）。
数据集里 C2-SYN 的样本因此在自己的授权范围内无法检索，指标被污染。

本脚本：
  1. 量化受污染的子问题数；
  2. 按身份切分，分别给出 C1-SYN（有效）与 C2-SYN（无效）的指标；
  3. 给出「仅 C1-SYN 有效子集」的修正口径指标。
"""
from __future__ import annotations
import json, os, sys
from collections import Counter
sys.stdout.reconfigure(encoding="utf-8")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DATA = os.path.join(REPO, "evaluations", "round20", "round20_multi_question.jsonl")
ANS = os.path.join(REPO, "reports", "phase-05", "round21e-lead-answers-v2-grounded.json")
HR = os.path.join(REPO, "reports", "phase-05", "round21e-lead-human-reviewed-v2.json")
DECOMP = os.path.join(REPO, "reports", "phase-05", "round21f-lead-eg6-decomposition.json")
OUT = os.path.join(REPO, "reports", "phase-05", "round21g-lead-identity-contamination.json")


def main():
    ident = {}
    for line in open(DATA, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        s = json.loads(line)
        for sub in s.get("subs") or []:
            ident[(s["id"], sub.get("sub_id"))] = tuple(s.get("identity") or [])

    ans = json.load(open(ANS, encoding="utf-8"))
    rows = [r for r in ans["rows"] if r.get("answerable")]
    hr = json.load(open(HR, encoding="utf-8"))
    correct = {(r["sample_id"], r["sub_id"]) for r in hr.get("records", [])
               if r.get("human_label") == "CORRECT"}

    groups = {"C1-SYN": [], "C2-SYN": []}
    for r in rows:
        key = (r["sample_id"], r["sub_id"])
        idt = ident.get(key, ("?",))
        g = "C2-SYN" if "C2-SYN" in idt else "C1-SYN"
        groups[g].append(r)

    def stats(sub):
        n = len(sub)
        correct_n = sum(1 for r in sub if (r["sample_id"], r["sub_id"]) in correct)
        l2 = sum(1 for r in sub if r.get("cls") == "L2_GROUNDED_CORRECT")
        sup = sum(1 for r in sub if (r.get("support") or {}).get("supported"))
        return {"n_answerable": n,
                "human_v2_correct": correct_n,
                "human_v2_rate": round(correct_n / n, 4) if n else None,
                "auto_L2": l2, "auto_L2_rate": round(l2 / n, 4) if n else None,
                "gt_support": sup, "gt_support_rate": round(sup / n, 4) if n else None}

    decomp = json.load(open(DECOMP, encoding="utf-8"))
    b4 = decomp["detail"]["B4_different_doc"]
    b4_idents = Counter()
    for it in b4:
        idt = ident.get((it["sample_id"], it["sub_id"]), ("?",))
        b4_idents["C2-SYN" if "C2-SYN" in idt else "C1-SYN"] += 1

    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "finding": {
            "title": "Round 21-E/F 答案评测存在身份口径污染",
            "detail": "eval_round21e_answers_v2.py 对所有 104 个子问题硬编码 "
                      "SA={'X-Session-Token':'demo-student-a'}，而 demo-student-a 是 C1-SYN；"
                      "数据集里 C2-SYN 的样本因此在自己的授权范围外检索。",
            "config_gap": "demo-student-b 的 task_version_id 为 TV-SYN-OTHER-CLASS，"
                          "但 published_tasks 表里没有 C2-SYN 的任何记录，"
                          "因此 C2-SYN 样本无法通过合法身份正确评测。",
            "impact": "C2-SYN 的有答案子问题指标**不可信**，B4 跨文档桶被显著放大。",
        },
        "contamination": {
            "answerable_total": len(rows),
            "by_identity": {g: len(v) for g, v in groups.items()},
            "contaminated_answerable": len(groups["C2-SYN"]),
            "contaminated_ratio": round(len(groups["C2-SYN"]) / len(rows), 4) if rows else None,
            "b4_by_identity": dict(b4_idents),
        },
        "metrics_by_identity": {g: stats(v) for g, v in groups.items()},
        "authoritative_subset": {
            "definition": "仅 C1-SYN 的有答案子问题（身份与评测所用 demo-student-a 一致）",
            **stats(groups["C1-SYN"]),
        },
        "invalid_subset": {
            "definition": "C2-SYN 的有答案子问题（评测时用了 C1-SYN 身份，指标不可信）",
            **stats(groups["C2-SYN"]),
        },
    }
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== 身份口径污染量化 ===")
    print("  有答案子问题总数:", len(rows))
    print("  按身份:", {g: len(v) for g, v in groups.items()})
    print("  受污染(C2-SYN):", len(groups["C2-SYN"]),
          "= %.2f%%" % (100.0 * len(groups["C2-SYN"]) / len(rows)))
    print("  B4 20 条按身份:", dict(b4_idents))
    print()
    for g in ("C1-SYN", "C2-SYN"):
        s = stats(groups[g])
        print("  %s: n=%d | 人工v2 %s | 自动L2 %s | GT支持 %s" % (
            g, s["n_answerable"], s["human_v2_rate"], s["auto_L2_rate"], s["gt_support_rate"]))
    print("saved:", OUT)


if __name__ == "__main__":
    main()
