
# -*- coding: utf-8 -*-
"""C 组 19 vs 20 逐例差异定位。"""
import json
L=json.load(open("reports/phase-01/round21b-lead-ablation.json",encoding="utf-8"))
B=json.load(open("reports/phase-01/round21b-b-ablation-raw.json",encoding="utf-8"))
lc=L["variants"]["C"]; bc=B["variants"]["C"]
print("LEAD C: misanswered=%s misanswer_rate=%s rejected=%s gt_hit=%s" % (
    lc["misanswered"],lc["misanswer_rate"],lc["rejected"],lc["gt_hit"]))
print("B    C: misanswered=%s misanswer_rate=%s" % (
    bc["metrics"].get("noa_mis"),bc["metrics"].get("noa_mis_rate")))
print("B C metrics keys:", list(bc["metrics"].keys()))
print()
# 逐例对比无答案子问题
def noans(rows, key_ab="answerable"):
    return {(r["sample_id"],r["sub_id"]):r for r in rows if not r[key_ab]}
ln=noans(lc["rows"]); bn=noans(bc["rows"])
print("无答案条数: LEAD=%d B=%d  键一致=%s" % (len(ln),len(bn),set(ln)==set(bn)))
print()
# LEAD 判误答: n_cit>0；B 判误答: n_cit>0
l_mis={k for k,r in ln.items() if (r.get("n_cit") or 0)>0}
b_mis={k for k,r in bn.items() if (r.get("n_cit") or 0)>0}
print("LEAD 误答:",len(l_mis),"  B 误答:",len(b_mis))
print("只在 LEAD 算误答:",sorted(l_mis-b_mis))
print("只在 B 算误答:",sorted(b_mis-l_mis))
print()
for k in sorted(l_mis ^ b_mis):
    lr=ln.get(k) or {}; br=bn.get(k) or {}
    print("="*70)
    print("%s/%s %s" % (k[0],k[1],(lr.get("query") or br.get("sub_query") or "")[:60]))
    print("  LEAD: n_cand=%s n_cit=%s abstain=%s code=%s dim=%s" % (
        lr.get("n_cand"),lr.get("n_cit"),lr.get("abstain"),lr.get("code"),lr.get("dim")))
    print("  B   : n_raw=%s n_out=%s n_cit=%s abstain=%s code=%s dim=%s novel_fix=%s" % (
        br.get("n_raw"),br.get("n_out"),br.get("n_cit"),br.get("abstain"),
        br.get("code"),br.get("dim"),br.get("novel_fix")))
