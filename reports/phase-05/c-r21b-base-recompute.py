import sys, json, collections; sys.path.insert(0,".")
p = "reports/phase-01/round21-b-evidence-raw.json"
d = json.load(open(p, encoding="utf-8"))
rows = d["rows"]
print("="*80)
print("独立复算 BASE 基准数字（不采信 B 自述）")
print("="*80)
print("n_subs =", d.get("n_subs"), " rows =", len(rows))
print()
ans = [r for r in rows if r.get("answerable")]
noans = [r for r in rows if not r.get("answerable")]
print("有答案 GT =", len(ans), " 无答案 GT =", len(noans))
print()
# 有答案：evidence_hit 命中数（GT 证据是否被召回）
ans_hit = [r for r in ans if r.get("evidence_hit")]
print("[有答案] GT证据命中(evidence_hit=True) = %d / %d = %.4f" % (len(ans_hit), len(ans), len(ans_hit)/max(1,len(ans))))
# 有答案：被误拒（n_cit==0）
ans_rej = [r for r in ans if int(r.get("n_cit") or 0) == 0]
print("[有答案] 误拒(n_cit=0) = %d / %d = %.4f" % (len(ans_rej), len(ans), len(ans_rej)/max(1,len(ans))))
# 有答案：真正答对 = 有引用 且 evidence_hit
ans_ok = [r for r in ans if int(r.get("n_cit") or 0) > 0 and r.get("evidence_hit")]
print("[有答案] 答对(n_cit>0 且 evidence_hit) = %d / %d = %.4f" % (len(ans_ok), len(ans), len(ans_ok)/max(1,len(ans))))
print()
# 无答案：误答（n_cit>0）
noans_fa = [r for r in noans if int(r.get("n_cit") or 0) > 0]
print("[无答案] 误答(n_cit>0) = %d / %d = %.4f" % (len(noans_fa), len(noans), len(noans_fa)/max(1,len(noans))))
print()
print("=== assess 字段分布 ===")
print(" 有答案:", dict(collections.Counter(str(r.get("assess")) for r in ans)))
print(" 无答案:", dict(collections.Counter(str(r.get("assess")) for r in noans)))
print()
print("=== reason 分布（无答案误答的）===")
print(" ", dict(collections.Counter(str(r.get("reason")) for r in noans_fa)))