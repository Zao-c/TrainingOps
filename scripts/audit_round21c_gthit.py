
# -*- coding: utf-8 -*-
"""问题 2/3：GT 命中口径 + 最终正确率是否只是代理指标。"""
import json
L=json.load(open("reports/phase-01/round21b-lead-ablation.json",encoding="utf-8"))
B=json.load(open("reports/phase-01/round21b-b-ablation-raw.json",encoding="utf-8"))
print("="*76); print("BASE 变体：两个 GT 口径对比"); print("="*76)
lb=L["variants"]["BASE"]; bb=B["variants"]["BASE"]
la=[r for r in lb["rows"] if r["answerable"]]
ba=[r for r in bb["rows"] if r["answerable"]]
print("有答案子问题: LEAD=%d B=%d" % (len(la),len(ba)))
print()
# LEAD: evidence_hit + n_cit>0 => 判据放行后命中
l_post=sum(1 for r in la if r.get("evidence_hit") and (r.get("n_cit") or 0)>0)
l_raw=sum(1 for r in la if r.get("evidence_hit"))
print("LEAD evidence_hit(全部)      : %d" % l_raw)
print("LEAD evidence_hit 且 n_cit>0 : %d  <- 判据放行后" % l_post)
print()
# B: evidence_hit + n_out>0
b_post=sum(1 for r in ba if r.get("evidence_hit") and (r.get("n_out") or 0)>0)
b_raw=sum(1 for r in ba if r.get("evidence_hit"))
print("B    evidence_hit(全部)      : %d" % b_raw)
print("B    evidence_hit 且 n_out>0 : %d  <- 判据放行后" % b_post)
print()
print("B 的 metrics:")
for k in ("n_gt_hit","gt_hit_rate","n_final_ok","final_correct_rate",
          "n_ans_rej","n_ans_rej_with_gt","citation_accuracy","n_cit_ok","n_answered"):
    print("   %-22s = %s" % (k,bb["metrics"].get(k)))
print()
print("="*76); print("关键：B 报的 BASE GT命中 40/69 是哪个口径？"); print("="*76)
print("  n_gt_hit = %s (40) -> gt_hit_rate = %.4f" % (
    bb["metrics"].get("n_gt_hit"), bb["metrics"].get("gt_hit_rate")))
print("  而 evidence_hit 计数 = %d" % b_raw)
print("  而 判据放行后 = %d" % b_post)
print("  -> n_gt_hit 用的是「原始候选命中」口径（未受判据影响）")
print()
print("LEAD 报的 BASE 37/69 是哪个口径？")
print("  gt_hit = %s, final_correct = %s" % (lb["gt_hit"],lb["final_correct"]))
print("  -> LEAD 的 gt_hit 用的是「判据放行后」口径")
