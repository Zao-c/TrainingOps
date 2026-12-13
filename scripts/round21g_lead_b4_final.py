# -*- coding: utf-8 -*-
"""Round 21-G / Lead：B4 归因的最终版（纳入身份口径污染）。

上一版把「GT 排名 1-2 却未被引用」判成 R6（GT 质量问题），这是错的。
真相是：这些样本属 C2-SYN，而评测用 C1-SYN 身份跑，所以评测引用的是一批
C1-SYN 能看到的文档。因此该桶应单列为 R0_IDENTITY_MISMATCH。
"""
from __future__ import annotations
import io, json, os, sys
from collections import Counter
sys.stdout.reconfigure(encoding="utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.join(REPO, "reports", "phase-01", "round21g-a-b4-attribution.json")
IDENT = os.path.join(REPO, "reports", "phase-05", "round21g-lead-identity-contamination.json")
OUT = os.path.join(REPO, "reports", "phase-01", "round21g-a-b4-attribution-final.json")


def main():
    base = json.load(io.open(BASE, encoding="utf-8"))
    ident = json.load(io.open(IDENT, encoding="utf-8"))
    # 用 contamination 里的 identity 映射判断样本归属
    # （records 里已带 identity 字段，直接用）
    final = []
    for r in base["records"]:
        idt = r.get("identity") or []
        is_c2 = "C2-SYN" in idt
        rank = r.get("gt_rank_in_top10")
        old = r.get("root_cause")
        if is_c2:
            cause = "R0_IDENTITY_MISMATCH"
            note = ("样本属 C2-SYN，但评测用 demo-student-a(C1-SYN) 身份运行；"
                    "GT 在本班正确身份下排名 %s，说明检索本身可能没问题，是身份口径错误。"
                    % ("不可测" if rank is None else str(rank)))
        elif rank is None:
            cause = "R1_NOT_RECALLED"
            note = "C1-SYN 正确身份下 GT 不在 top10 —— 真实召回缺口"
        elif rank > 3:
            cause = "R2_RANKED_TOO_LOW"
            note = "GT 在 top10 但排名 %d > 3，未进默认引用位" % rank
        else:
            cause = old
            note = "GT 排名 %d" % rank
        final.append({**r, "root_cause": cause, "cause_note": note,
                      "previous_root_cause": old})

    cnt = Counter(x["root_cause"] for x in final)
    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "revision_note": (
            "上一版（round21g-a-b4-attribution.json）把 11 条判为 R6_GT_OR_QUALITY，"
            "这是误判：根因是身份口径污染（C2-SYN 样本被用 C1-SYN 身份评测），"
            "因此本轮新增 R0_IDENTITY_MISMATCH 并重新归类。保留上一版作为过程证据。"),
        "root_cause_counts": dict(cnt),
        "definitions": {
            "R0_IDENTITY_MISMATCH": "样本属 C2-SYN，评测却用 C1-SYN 身份 —— 身份口径污染（本轮最大发现）",
            "R1_NOT_RECALLED": "C1-SYN 正确身份下 GT 不在 top10 —— 真实召回缺口",
            "R2_RANKED_TOO_LOW": "GT 在 top10 但排名 > 3，未进默认引用位",
            "R4_ANSWER_PICKED_OTHER": "GT 已被引用但答案未取材于它",
            "R5_EQUIVALENT_OR_GT_NARROW": "标注/等价性判定问题",
            "R6_GT_OR_QUALITY": "GT chunk 本身不合格",
        },
        "records": final,
    }
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== B4 归因（最终版，含身份污染） ===")
    for k, v in cnt.most_common():
        print("  %-28s %d" % (k, v))
    print()
    for x in final:
        print("  %s/%s %-28s rank=%-4s %s" % (
            x["sample_id"], x["sub_id"], x["root_cause"],
            x.get("gt_rank_in_top10"), (x.get("query") or "")[:26]))
    print("saved:", OUT)


if __name__ == "__main__":
    main()
