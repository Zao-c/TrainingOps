# -*- coding: utf-8 -*-
import json, sys
sys.stdout.reconfigure(encoding="utf-8")
d = json.load(open("reports/phase-05/round21e-lead-answers-grounded.json", encoding="utf-8"))
rows = d["rows"]
def clean(t):
    return str(t or "").replace(chr(10), " ").replace(chr(13), " ")
print("=== 有答案 L1_PARTIAL 抽样（前 8 条）===")
n = 0
for r in rows:
    if r["answerable"] and r["cls"] == "L1_PARTIAL":
        n += 1
        if n <= 8:
            print()
            print("%s/%s  Q: %s" % (r["sample_id"], r["sub_id"], r["q"][:52]))
            print("   ANSWER: %s" % clean(r["answer"])[:260])
            print("   BODY  : %s" % clean(r["body"])[:200])
print()
print("L1_PARTIAL 有答案总数:", n)
print()
print("=== 有答案 L2 抽样（前 3 条）===")
n2 = 0
for r in rows:
    if r["answerable"] and r["cls"] == "L2_GROUNDED_CORRECT":
        n2 += 1
        if n2 <= 3:
            print()
            print("%s/%s  Q: %s" % (r["sample_id"], r["sub_id"], r["q"][:52]))
            print("   ANSWER: %s" % clean(r["answer"])[:240])