# -*- coding: utf-8 -*-
"""Round 21-G / Lead：12 条争议 GT 的双口径评测（69 全量 vs 57 资格明确）。

争议 12 条来源：reports/phase-05/round21e-c-gt-remap.md
（GT 位于 excluded/unrelated 的 5 份转换副本 PDF，SAFE+indexed，
 已回填 usage_scope=staff_only / metric_eligible=pending，教学方未裁定）
"""
from __future__ import annotations
import io, json, os, re, sys
from collections import Counter
sys.stdout.reconfigure(encoding="utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HR = os.path.join(REPO, "reports", "phase-05", "round21e-lead-human-reviewed-v2.json")
ANS = os.path.join(REPO, "reports", "phase-05", "round21e-lead-answers-v2-grounded.json")
IDENT = os.path.join(REPO, "reports", "phase-05", "round21g-lead-identity-contamination.json")
REMARK = os.path.join(REPO, "reports", "phase-05", "round21e-c-gt-remap.md")
OUT = os.path.join(REPO, "reports", "phase-05", "round21g-lead-gt-dual-caliber.json")

# 争议 12 条（sample_id, sub_id）——从 round21e-c-gt-remap.md 表 1 逐条抄录
DISPUTED = [
    ("R20-D-001", "S1"), ("R20-D-001", "S2"), ("R20-D-001", "S3"),
    ("R20-D-002", "S1"), ("R20-D-002", "S2"),
    ("R20-D-004", "S1"), ("R20-D-004", "S2"),
    ("R20-D-005", "S1"), ("R20-D-005", "S2"),
    ("R20-D-026", "S1"),
    ("R20-D-027", "S1"), ("R20-D-027", "S3"),
]


def stat(sub_answers, correct_set):
    n = len(sub_answers)
    c = sum(1 for r in sub_answers if (r["sample_id"], r["sub_id"]) in correct_set)
    l2 = sum(1 for r in sub_answers if r.get("cls") == "L2_GROUNDED_CORRECT")
    sup = sum(1 for r in sub_answers if (r.get("support") or {}).get("supported"))
    return {
        "n": n,
        "human_v2_correct": c, "human_v2_rate": round(c / n, 4) if n else None,
        "auto_L2": l2, "auto_L2_rate": round(l2 / n, 4) if n else None,
        "gt_support": sup, "gt_support_rate": round(sup / n, 4) if n else None,
    }


def main():
    ans = json.load(open(ANS, encoding="utf-8"))
    rows = [r for r in ans["rows"] if r.get("answerable")]
    hr = json.load(open(HR, encoding="utf-8"))
    correct = {(r["sample_id"], r["sub_id"]) for r in hr.get("records", [])
               if r.get("human_label") == "CORRECT"}
    disputed = set(DISPUTED)

    excluded = [r for r in rows if (r["sample_id"], r["sub_id"]) in disputed]
    qualified = [r for r in rows if (r["sample_id"], r["sub_id"]) not in disputed]
    missing = [k for k in disputed if k not in {(r["sample_id"], r["sub_id"]) for r in rows}]

    # 交叉核对：被排除的 12 条是否确实都来自 staff_only/pending GT
    idt = json.load(open(IDENT, encoding="utf-8"))

    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "disputed_source": os.path.basename(REMARK),
        "disputed_count": len(DISPUTED),
        "disputed_not_found_in_answerable": missing,
        "exclusion_reason": (
            "这 12 条的 GT 位于 excluded/unrelated 下的 5 份「转换副本」PDF；"
            "它们 SAFE+indexed，但已被回填 usage_scope=staff_only、metric_eligible=pending，"
            "教学方尚未裁定其业务用途。按『资格明确』口径应排除；"
            "全库 530 份文档中没有任何内容等价的已授权替代（Round 21-E 实测 0/12，"
            "最优 4-gram 覆盖率 0.0104–0.1444，远低于 0.60 阈值）。"),
        "calibers": {
            "A_full_69": {"definition": "全部 69 个有答案子问题（含 12 条争议 GT）",
                          **stat(rows, correct)},
            "B_qualified_57": {"definition": "排除 12 条争议 GT 后的 57 个有答案子问题",
                               **stat(qualified, correct)},
            "C_excluded_12": {"definition": "被排除的 12 条单独统计（不并入任何达标口径）",
                              **stat(excluded, correct)},
        },
        "identity_note": {
            "source": os.path.basename(IDENT),
            "warning": idt["finding"]["detail"],
            "contaminated_counts": idt["contamination"]["by_identity"],
        },
        "disputed_records": [
            {"sample_id": r["sample_id"], "sub_id": r["sub_id"], "q": r.get("q"),
             "cls_auto": r.get("cls"),
             "human_v2": next((h.get("human_label") for h in hr.get("records", [])
                               if h["sample_id"] == r["sample_id"] and h["sub_id"] == r["sub_id"]), None),
             "gt_support": (r.get("support") or {}).get("supported"),
             "body": str(r.get("body") or "")[:120]}
            for r in excluded
        ],
    }
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== 12 条争议 GT 双口径 ===")
    for k in ("A_full_69", "B_qualified_57", "C_excluded_12"):
        c = out["calibers"][k]
        print("  %-16s n=%-3d 人工v2=%-8s 自动L2=%-8s GT支持=%s" % (
            k, c["n"], c["human_v2_rate"], c["auto_L2_rate"], c["gt_support_rate"]))
    print("  争议 12 条未在可答集中找到:", missing)
    print("saved:", OUT)


if __name__ == "__main__":
    main()
