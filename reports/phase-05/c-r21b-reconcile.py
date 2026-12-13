import sys, json, collections; sys.path.insert(0,".")
d = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
rows = d["rows"]
ans = [r for r in rows if r.get("answerable")]
noans = [r for r in rows if not r.get("answerable")]
print("="*80)
print("差异核查：为什么我算出 41/69=0.5942，而 Lead 报 53.62%？")
print("="*80)
print()
print("[1] 我的口径 A: n_cit>0 且 evidence_hit -> %d/%d = %.4f" % (
    sum(1 for r in ans if int(r.get("n_cit") or 0)>0 and r.get("evidence_hit")), len(ans),
    sum(1 for r in ans if int(r.get("n_cit") or 0)>0 and r.get("evidence_hit"))/len(ans)))
print("[2] 仅 evidence_hit（不管 n_cit）-> %d/%d = %.4f" % (
    sum(1 for r in ans if r.get("evidence_hit")), len(ans),
    sum(1 for r in ans if r.get("evidence_hit"))/len(ans)))
print("[3] 53.62% 对应的分子 =", round(0.5362*len(ans), 2), "（若分母 69）")
print("    或分母为 74? 0.5362*74 =", round(0.5362*74,2))
print()
# 检查是否有其他字段可用于「答对」
print("[4] 样本字段值示例：")
for r in ans[:3]:
    print("   ", {k: r.get(k) for k in ("sample_id","sub_id","n_cit","evidence_hit","resolved","reason","assess") if k in r})
print()
# 统计 resolved 字段
print("[5] resolved 分布（有答案）:", dict(collections.Counter(str(r.get("resolved")) for r in ans)))
print("[6] n_cit 分布（有答案）:", dict(collections.Counter(int(r.get("n_cit") or 0) for r in ans)))
print()
print("[7] 有答案里 evidence_hit=True 但 n_cit=0 的（矛盾样本）:",
      sum(1 for r in ans if r.get("evidence_hit") and int(r.get("n_cit") or 0)==0))
print("[8] 有答案里 evidence_hit=False 且 n_cit>0 的（答错但有引用）:",
      sum(1 for r in ans if not r.get("evidence_hit") and int(r.get("n_cit") or 0)>0))