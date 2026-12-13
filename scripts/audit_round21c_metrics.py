
# -*- coding: utf-8 -*-
"""五组变体的核心指标交叉核对。"""
import json
L=json.load(open("reports/phase-01/round21b-lead-ablation.json",encoding="utf-8"))
B=json.load(open("reports/phase-01/round21b-b-ablation-raw.json",encoding="utf-8"))
for name,D in (("LEAD",L),("B",B)):
    print("="*76); print(name)
    for v,obj in D["variants"].items():
        if isinstance(obj,dict):
            keys=[k for k in obj.keys() if k!="rows" and not isinstance(obj[k],list)]
            print("  %-4s %s" % (v, json.dumps({k:obj[k] for k in keys},ensure_ascii=False)[:220]))
        else:
            print("  %-4s (list len=%d)" % (v,len(obj)))
print()
print("=== 变体结构深看 ===")
for name,D in (("LEAD",L),("B",B)):
    v=D["variants"]["C"]
    print(name,"C keys:",list(v.keys()) if isinstance(v,dict) else type(v))
    if isinstance(v,dict):
        for k,val in v.items():
            if isinstance(val,list):
                print("   %s: list len=%d" % (k,len(val)))
                if val and isinstance(val[0],dict): print("      item keys:",list(val[0].keys())[:18])
