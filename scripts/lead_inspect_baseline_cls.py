# -*- coding: utf-8 -*-
import json, sys
sys.stdout.reconfigure(encoding="utf-8")
d = json.load(open("reports/phase-05/round21e-lead-answers-baseline.json", encoding="utf-8"))
rows = d["rows"]
print("=== 无答案子问题里被判 L1_PARTIAL 的样本 ===")
n = 0
for r in rows:
    if not r["answerable"] and r["cls"] == "L1_PARTIAL":
        n += 1
        if n <= 5:
            print("%s/%s q=%s" % (r["sample_id"], r["sub_id"], r["q"][:40]))
            print("   answer:", str(r["answer"])[:180])
            print("   body  :", str(r["body"])[:180])
print("count:", n)
print()
print("=== 有答案里 L1_PARTIAL 的 4 条 ===")
for r in rows:
    if r["answerable"] and r["cls"] == "L1_PARTIAL":
        print("%s/%s q=%s" % (r["sample_id"], r["sub_id"], r["q"][:50]))
        print("   body:", str(r["body"])[:200])
