"""核对两种口径差异：落盘快照(48/69) vs 真实服务(51/69)。"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "reports/phase-05/round21d-a-a2-vs-a3.json"
snap = json.load(open(D, encoding="utf-8"))
combos = json.load(open("reports/phase-05/round21d-a-combos.json", encoding="utf-8"))
svc = combos["combos"]["A3"]["chains"]["service"]["rows"]
snap_hit = {r["sample_id"]+"/"+r["sub_id"]: r["hit_a3"] for r in snap["rows"]}
svc_hit = {r["sample_id"]+"/"+r["sub_id"]: r["gt_in_citations"] for r in svc if r["answerable"]}
only_svc = [k for k in svc_hit if svc_hit.get(k) and not snap_hit.get(k)]
only_snap = [k for k in snap_hit if snap_hit.get(k) and not svc_hit.get(k)]
print("快照命中 %d, 真实服务命中 %d" % (sum(snap_hit.values()), sum(svc_hit.values())))
print("仅真实服务命中 (%d): %r" % (len(only_svc), only_svc))
print("仅快照命中 (%d): %r" % (len(only_snap), only_snap))
# 差异样本的候选差异
snapsubs = {r["sample_id"]+"/"+r["sub_id"]: r for r in snap["rows"]}
for k in only_svc[:5]:
    sid, sub = k.split("/")
    src = [r for r in svc if r["sample_id"]==sid and r["sub_id"]==sub][0]
    snapr = snapsubs.get(k) or {}
    print("\n%s" % k)
    print("  真实: cand=%r cit=%r" % (src.get("candidate_ids"), src.get("citation_ids")))
    print("  快照: a2=%r a3=%r" % (snapr.get("a2"), snapr.get("a3")))
