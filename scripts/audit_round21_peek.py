
# -*- coding: utf-8 -*-
"""数据源结构勘察（只读）。"""
import json, os
R="reports/phase-01"
def peek(name, path):
    d=json.load(open(path,encoding="utf-8"))
    print("="*70); print(name)
    print("  type:", type(d).__name__)
    if isinstance(d, dict):
        print("  keys:", list(d.keys())[:12])
        for k in list(d.keys())[:3]:
            v=d[k]
            if isinstance(v,list):
                print("   %s: list len=%d" % (k,len(v)))
                if v and isinstance(v[0],dict): print("      item keys:", list(v[0].keys())[:14])
            elif isinstance(v,dict):
                print("   %s: dict keys=%s" % (k,list(v.keys())[:10]))
            else:
                print("   %s = %r" % (k,v))
    elif isinstance(d, list):
        print("  list len:", len(d))
        if d and isinstance(d[0],dict): print("  item keys:", list(d[0].keys())[:16])
peek("lead-layers", R+"/round21-lead-layers.json")
peek("a-layers", R+"/round21-a-layers.json")
peek("b-evidence-raw", R+"/round21-b-evidence-raw.json")
peek("oracle-recheck", R+"/test-evidence/diag21-oracle-recheck.json")
