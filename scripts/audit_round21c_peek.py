
# -*- coding: utf-8 -*-
"""Round 21-C 前置审计：数据源结构勘察（只读）。"""
import json
def peek(name, path):
    d=json.load(open(path,encoding="utf-8"))
    print("="*72); print(name, "|", type(d).__name__)
    if isinstance(d,dict):
        print("  keys:", list(d.keys())[:14])
        for k in list(d.keys())[:6]:
            v=d[k]
            if isinstance(v,list):
                print("   %s: list len=%d" % (k,len(v)))
                if v and isinstance(v[0],dict): print("      item keys:", list(v[0].keys())[:16])
            elif isinstance(v,dict):
                print("   %s: dict keys=%s" % (k,list(v.keys())[:12]))
            else:
                print("   %s = %r" % (k,v))
peek("lead-ablation","reports/phase-01/round21b-lead-ablation.json")
peek("b-ablation-raw","reports/phase-01/round21b-b-ablation-raw.json")
peek("c-verify","reports/phase-05/round21b-c-verify.json")
