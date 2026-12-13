
# -*- coding: utf-8 -*-
"""19 vs 20 根因：B 的 n_cit 语义与 LEAD 不同。

观察：B 的 C 组记录 n_out=0 但 n_cit=10 —— 说明 n_cit 是「候选数」不是「引用数」。
"""
import json
L=json.load(open("reports/phase-01/round21b-lead-ablation.json",encoding="utf-8"))
B=json.load(open("reports/phase-01/round21b-b-ablation-raw.json",encoding="utf-8"))
lc=L["variants"]["C"]; bc=B["variants"]["C"]
ln={(r["sample_id"],r["sub_id"]):r for r in lc["rows"] if not r["answerable"]}
bn={(r["sample_id"],r["sub_id"]):r for r in bc["rows"] if not r["answerable"]}
print("="*76)
print("B 的字段语义验证（n_cit vs n_out vs n_raw）")
print("="*76)
print("%-16s %-8s %-8s %-8s %-8s %-8s" % ("sub","n_raw","n_out","n_cit","abstain","evidence_hit"))
for k in sorted(bn)[:8]:
    r=bn[k]
    print("%-16s %-8s %-8s %-8s %-8s %-8s" % (
        "%s/%s"%(k[0],k[1]),r.get("n_raw"),r.get("n_out"),r.get("n_cit"),
        r.get("abstain"),r.get("evidence_hit")))
print()
print("="*76)
print("正确口径对比（无答案 35 条）")
print("="*76)
# LEAD: n_cit>0 = 误答
lead_mis=[k for k,r in ln.items() if (r.get("n_cit") or 0)>0]
# B: n_out>0 = 误答（n_out 才是放行后引用数）
b_mis_out=[k for k,r in bn.items() if (r.get("n_out") or 0)>0]
# B: n_cit>0 = 用错字段会得 35
b_mis_cit=[k for k,r in bn.items() if (r.get("n_cit") or 0)>0]
print("LEAD n_cit>0 误答        : %d" % len(lead_mis))
print("B    n_out>0 误答(正确)  : %d" % len(b_mis_out))
print("B    n_cit>0 误答(错字段): %d" % len(b_mis_cit))
print()
print("LEAD vs B(n_out) 差异:",sorted(set(lead_mis)^set(b_mis_out)))
print()
print("="*76)
print("B 的 metrics.noa_false_answer 官方值")
print("="*76)
print("  noa_false_answer =",bc["metrics"].get("noa_false_answer"))
print("  n_noa_fa         =",bc["metrics"].get("n_noa_fa"))
print("  noa_abstain_ok   =",bc["metrics"].get("noa_abstain_ok"))
print("  n_noa_ok         =",bc["metrics"].get("n_noa_ok"))
