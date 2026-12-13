# -*- coding: utf-8 -*-
"""A2 vs A3 逐样本差异：用**真实 evidence_select 模块**（不是离线原型）。

输入 reports/phase-01/round21d-a-candidates.json（top10 候选含正文），
对每个有答案子问题比较：
  A2 = 候选前 3 条（纯排名截断）
  A3 = 真实 evidence_select.select_evidence(..., k=3)
输出逐样本对照（救回/丢失/两都命中/两都不命中），并统计「精选误删 GT」。
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.rag import evidence_select as ES

D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
ans = [r for r in subs if r["answerable"]]

def ids(cands):
    return [c["chunk_id"] for c in cands]

rows = []
for r in ans:
    cands = r["candidates"]
    exp = set(r["expected"])
    a2 = ids(cands[:3])
    sel = ES.select_evidence(r["sub_query"], cands, k=3)
    a3 = [c["chunk_id"] for c in sel["selected"]]
    hit2 = bool(exp & set(a2))
    hit3 = bool(exp & set(a3))
    raw_hit = bool(exp & set(ids(cands)))
    # 精选误删 GT：GT 在 10 条候选里，但精选后不在 citations 里
    dropped = raw_hit and not hit3
    rows.append({"sample_id": r["sample_id"], "sub_id": r["sub_id"],
                 "query": r["sub_query"], "gt_positions": r["gt_positions"],
                 "a2": a2, "a3": a3, "hit_a2": hit2, "hit_a3": hit3,
                 "raw_hit": raw_hit, "dropped_by_select": dropped,
                 "select_applied": sel["applied"],
                 "select_fallback": sel["fallback"],
                 "gated_out": sel["gated_out"],
                 "n_candidates": len(cands)})

n = len(rows)
h2 = sum(1 for x in rows if x["hit_a2"])
h3 = sum(1 for x in rows if x["hit_a3"])
resc = [x for x in rows if x["hit_a3"] and not x["hit_a2"]]
lost = [x for x in rows if x["hit_a2"] and not x["hit_a3"]]
drop = [x for x in rows if x["dropped_by_select"]]
fb = [x for x in rows if not x["select_applied"]]

print("有答案子问题 %d" % n)
print("A2（10候选按排名截3） selected_evidence_recall = %d/%d = %.4f" % (h2, n, h2/float(n)))
print("A3（10候选真实精选3）   selected_evidence_recall = %d/%d = %.4f" % (h3, n, h3/float(n)))
print("净增益 = %+d 条（救回 %d，丢失 %d）" % (h3-h2, len(resc), len(lost)))
print("精选误删 GT（GT 在候选里但精选后没进 citations）= %d/%d = %.4f"
      % (len(drop), n, len(drop)/float(n)))
print("精选未生效(走兜底) = %d / %d" % (len(fb), n))
print()
print("--- 精选救回的样本（A2 丢、A3 中）---")
for x in resc:
    print("  %s/%s GT原排名%r  %s" % (x["sample_id"], x["sub_id"], x["gt_positions"], x["query"][:44]))
print()
print("--- 精选误删 GT 的样本 ---")
for x in drop:
    print("  %s/%s GT原排名%r gated_out=%d %s" % (x["sample_id"], x["sub_id"], x["gt_positions"], x["gated_out"], x["query"][:44]))
print()
print("--- 精选造成丢失的样本（A2 中、A3 不中）---")
for x in lost:
    print("  %s/%s GT原排名%r %s" % (x["sample_id"], x["sub_id"], x["gt_positions"], x["query"][:44]))

out = os.path.join("reports", "phase-05", "round21d-a-a2-vs-a3.json")
os.makedirs(os.path.dirname(out), exist_ok=True)
json.dump({"n": n, "a2": h2, "a3": h3,
           "rescued": [x["sample_id"]+"/"+x["sub_id"] for x in resc],
           "lost": [x["sample_id"]+"/"+x["sub_id"] for x in lost],
           "dropped_gt": [x["sample_id"]+"/"+x["sub_id"] for x in drop],
           "rows": rows}, open(out, "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("\n逐样本写入 %s" % out)
