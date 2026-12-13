import sys, json; sys.path.insert(0,".")
print("="*80)
print("补充验证 1：top_k=5 的 22 条误答 vs top_k=3 的 23 条，找出那 1 条差异")
print("="*80)
d = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
rows = d["rows"]
noans = [r for r in rows if not r.get("answerable")]
print("无答案 GT =", len(noans))
print()
# top_k=5 口径：n_cit > 0
k5_fa = [r for r in noans if int(r.get("n_cit") or 0) > 0]
print("[top_k=5] 误答 = %d / %d" % (len(k5_fa), len(noans)))
# 逐条列出，便于与 top_k=3 对比
print()
print("全部 35 条无答案样本的 n_cit（top_k=5 口径）：")
for r in noans:
    print("  %s/%s n_cit=%d reason=%-24s %s" % (
        r["sample_id"], r["sub_id"], int(r.get("n_cit") or 0),
        str(r.get("reason"))[:24], str(r.get("sub_query"))[:40]))