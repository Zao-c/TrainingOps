
# -*- coding: utf-8 -*-
"""核实 B 的 top_k 与 evidence_hit 判定口径（只读 B 的原始数据）。"""
import json
R="reports/phase-01"
b=json.load(open(R+"/round21-b-evidence-raw.json",encoding="utf-8"))
rows=b["rows"]
print("总行数:", len(rows))
# n_cit 分布 -> 推断 top_k
from collections import Counter
print("n_cit 分布:", dict(Counter(r.get("n_cit") for r in rows)))
print()
print("=== 一条有答案样本的完整结构 ===")
for r in rows:
    if r["answerable"]:
        print(json.dumps({k:v for k,v in r.items() if k!="citations"},ensure_ascii=False,indent=1))
        print("citations[0]:", json.dumps(r["citations"][0],ensure_ascii=False) if r["citations"] else None)
        break
print()
print("=== 那 4 条差异的 GT 在 B citations 里的位置 ===")
for r in rows:
    if r["sample_id"] in ("R20-D-001","R20-D-015","R20-D-025","R20-D-033"):
        exp=r.get("expected")
        gt=exp[0] if isinstance(exp,list) and exp else exp
        cits=[c.get("chunk_id") if isinstance(c,dict) else c for c in (r.get("citations") or [])]
        pos = cits.index(gt)+1 if gt in cits else None
        print("  %s/%s n_cit=%s GT位置=%s evidence_hit=%s" % (
            r["sample_id"],r["sub_id"],r.get("n_cit"),pos,r.get("evidence_hit")))
