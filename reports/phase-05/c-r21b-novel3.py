import sys, json; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.rag import CourseRAGService, build_syn_index
DB="assets/real/library.db"
grants = read_grants(DB)
d = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
idx = {(r["sample_id"], r["sub_id"]): r for r in d["rows"]}
TARGETS = [("R20-D-028","S1"), ("R20-D-003","S2"), ("R20-D-023","S2")]
print("="*88)
print("独立验证 3 条 novel-term 反例（任务书第 4 项）")
print("="*88)
for sid, sub in TARGETS:
    r = idx.get((sid, sub))
    print()
    if r is None:
        print("  %s/%s : 在 raw JSON 中未找到" % (sid, sub)); continue
    print("  %s/%s  answerable=%s" % (sid, sub, r.get("answerable")))
    print("     sub_query : %s" % r.get("sub_query"))
    print("     expected  : %s" % (r.get("expected"),))
    print("     n_cit=%s evidence_hit=%s reason=%s" % (r.get("n_cit"), r.get("evidence_hit"), r.get("reason")))
    a = r.get("assess") or {}
    print("     assess.code=%s reason=%s" % (a.get("code"), a.get("reason")))
    print("     unknown_terms=%s entities=%s" % (a.get("unknown_terms"), a.get("entities")))
    print("     entity_df=%s" % (a.get("entity_df"),))
    print("     detail=%s" % (str(a.get("detail"))[:120],))