import sys, json, sqlite3; sys.path.insert(0,".")
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import _fts_query, scope_conditions
from src.rag import retrieval as RET
DB="assets/real/library.db"
con = sqlite3.connect("file:"+DB+"?mode=ro", uri=True); con.row_factory = sqlite3.Row
print("="*88)
print("关键诊断：FTS 裸查询到底有没有候选？（绕开 assess_evidence 直接看）")
print("="*88)
qs = [("R20-D-028/S1","雷雨天巡视室外高压设备要穿什么？"),
      ("R20-D-023/S2","开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证？")]
roots = tuple(AUTHORIZED_ROOTS)
ph = ",".join("?" for _ in roots)
for label, q in qs:
    expr, _ = _fts_query(q)
    sql = ("select f.doc_id, f.unit_index, bm25(assets_fts) r from assets_fts f"
           " join documents d on d.doc_id=f.doc_id"
           " where assets_fts match ? and d.sensitive_status='SAFE'"
           " and d.extract_status='indexed' and d.source_root in (" + ph + ")"
           " order by bm25(assets_fts) limit 5")
    rows = con.execute(sql, (expr, *roots)).fetchall()
    print()
    print("  %s" % label)
    print("    FTS 裸候选数 = %d" % len(rows))
    for r in rows[:3]:
        print("      %s#%s  bm25=%.3f" % (r["doc_id"], r["unit_index"], r["r"]))
    plan = RET.build_multipath_plan(q)
    verdict = RET.assess_evidence(q, [dict(r) for r in rows], plan=plan)
    print("    assess_evidence: abstain=%s reason=%s code=%s" % (
        verdict.get("abstain"), verdict.get("reason"), verdict.get("code")))
    print("      unknown_terms=%s entities=%s model_phrases=%s" % (
        verdict.get("unknown_terms"), verdict.get("entities"), verdict.get("model_phrases")))
    print("      detail=%s" % (str(verdict.get("detail"))[:150],))