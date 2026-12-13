
# -*- coding: utf-8 -*-
"""严格复核 B 的 n_cit=0 是否合理：区分有答案/无答案。"""
import json
from collections import Counter
R="reports/phase-01"
b=json.load(open(R+"/round21-b-evidence-raw.json",encoding="utf-8"))
rows=b["rows"]
ans=[r for r in rows if r["answerable"]]
noans=[r for r in rows if not r["answerable"]]
print("有答案 %d / 无答案 %d" % (len(ans),len(noans)))
print()
print("=== 有答案样本的 n_cit 分布 ===")
print(dict(Counter(r.get("n_cit") for r in ans)))
print("=== 无答案样本的 n_cit 分布 ===")
print(dict(Counter(r.get("n_cit") for r in noans)))
print()
print("=== 有答案但 n_cit=0 的样本（异常！说明采集有问题）===")
for r in ans:
    if (r.get("n_cit") or 0)==0:
        print("  %s/%s %s" % (r["sample_id"],r["sub_id"],r["sub_query"][:50]))
        print("     resolved=%s reason=%s assess.code=%s" % (
            r.get("resolved"),r.get("reason"),(r.get("assess") or {}).get("code")))
print()
print("=== 无答案且 n_cit=0 的样本（正确拒答）===")
n=0
for r in noans:
    if (r.get("n_cit") or 0)==0:
        n+=1
print("  共 %d 条" % n)
print()
print("=== 无答案且 n_cit>0（误答）===")
n=0
for r in noans:
    if (r.get("n_cit") or 0)>0: n+=1
print("  共 %d 条" % n)
