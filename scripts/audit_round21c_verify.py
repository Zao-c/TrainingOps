
# -*- coding: utf-8 -*-
"""核实报告中引用的关键数字。"""
import json
B=json.load(open("reports/phase-01/round21b-b-ablation-raw.json",encoding="utf-8"))
bb=B["variants"]["BASE"]
print("=== B BASE metrics 核实 ===")
for k in ("n_ans","n_noa","n_gt_hit","gt_hit_rate","n_final_ok","final_correct_rate",
          "n_ans_rej","n_ans_rej_with_gt","citation_accuracy","n_cit_ok","n_answered",
          "n_noa_fa","n_noa_ok"):
    print("  %-22s = %s" % (k,bb["metrics"].get(k)))
print()
print("=== 五组 final_correct vs gt_hit 相等性 ===")
print("%-6s %-10s %-14s %-10s %-14s" % ("变体","B n_gt_hit","B final_ok","LEAD gt","LEAD final"))
L=json.load(open("reports/phase-01/round21b-lead-ablation.json",encoding="utf-8"))
for v in ("BASE","A5","A","B","C"):
    bm=B["variants"][v]["metrics"]; lv=L["variants"][v]
    print("%-6s %-10s %-14s %-10s %-14s" % (
        v,bm.get("n_gt_hit"),bm.get("n_final_ok"),lv.get("gt_hit"),lv.get("final_correct")))
print()
print("=== 无答案侧 BASE ===")
print("  n_noa_fa =",bb["metrics"].get("n_noa_fa"),"-> 22?")
print("  n_noa_ok =",bb["metrics"].get("n_noa_ok"))
