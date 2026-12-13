# -*- coding: utf-8 -*-
"""探索：GT 落在第 4-10 名的样本，GT 候选与干扰候选到底差在哪。"""
import json, os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
ans = [r for r in subs if r["answerable"]]

deep = [r for r in ans if r["gt_positions"] and r["gt_positions"][0] >= 3]
print("GT 排名>3 的有答案子问题: %d / %d" % (len(deep), len(ans)))
print()
for r in deep:
    gt = r["gt_positions"][0]
    print("=" * 100)
    print("%s/%s  GT排名=%d  n_cand=%d  query=%s" % (
        r["sample_id"], r["sub_id"], gt, r["n_candidates"], r["sub_query"]))
    for i, c in enumerate(r["candidates"]):
        mark = "  <<< GT" if c["chunk_id"] in set(r["expected"]) else ""
        body = (c["body_text"] or "").replace("\n", " ")[:150]
        print("  [%d] rank=%.3f %s | %s | %s%s" % (
            i, float(c["rank"] or 0), c["doc_id"][-6:], (c["heading"] or "")[:30], body, mark))
