
# -*- coding: utf-8 -*-
"""查 R20-D-046/S1 在 B 数据里的真实记录 + 全部 22 条误答清单。"""
import json
R="reports/phase-01"
b=json.load(open(R+"/round21-b-evidence-raw.json",encoding="utf-8"))
for r in b["rows"]:
    if r["sample_id"]=="R20-D-046":
        print("=== R20-D-046 全部子问题 ===")
        print(json.dumps({k:v for k,v in r.items() if k!="citations"},ensure_ascii=False,indent=1))
        print("citations:",r.get("citations"))
        print()
print("=== 无答案误答 22 条清单 ===")
n=0
for r in b["rows"]:
    if not r["answerable"] and (r.get("n_cit") or 0)>0:
        n+=1
        print("%2d. %s/%s n=%d %s" % (n,r["sample_id"],r["sub_id"],r["n_cit"],r["sub_query"][:46]))
