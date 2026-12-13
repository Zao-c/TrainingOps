import sys, json, sqlite3; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.rag import CourseRAGService, build_syn_index, retrieval as RET
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import _fts_query
DB="assets/real/library.db"
grants = read_grants(DB)
d = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
idx = {(r["sample_id"], r["sub_id"]): r for r in d["rows"]}
r = idx[("R20-D-028","S1")]
q = r["sub_query"]
key = tuple(r["identity"])
ctx = TrustedContext.from_session("eval-r21c", Role.STUDENT, "T-SYN", list(key), "t", "r")
sc = build_scope(grants, list(key))
tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline")
con = sqlite3.connect("file:"+DB+"?mode=ro", uri=True); con.row_factory = sqlite3.Row
expr, _ = _fts_query(q)
roots = tuple(AUTHORIZED_ROOTS)
ph = ",".join("?" for _ in roots)
sql = ("select f.doc_id, f.unit_index, bm25(assets_fts) r from assets_fts f"
       " join documents d on d.doc_id=f.doc_id"
       " where assets_fts match ? and d.sensitive_status='SAFE'"
       " and d.extract_status='indexed' and d.source_root in (" + ph + ")"
       " order by bm25(assets_fts) limit 5")
rows = [dict(x) for x in con.execute(sql, (expr, *roots)).fetchall()]
plan = RET.build_multipath_plan(q)
print("="*88)
print("判定差异根因：corpus_df / corpus_units 参数的影响")
print("="*88)
v1 = RET.assess_evidence(q, rows, plan=plan)
print()
print("[1] 不传 corpus_df/corpus_units:")
print("    abstain=%s code=%s" % (v1.get("abstain"), v1.get("code")))
v2 = RET.assess_evidence(q, rows, plan=plan,
                         corpus_df=svc._evidence_df_probe(con),
                         corpus_units=svc._corpus_units(con))
print()
print("[2] 传 corpus_df + corpus_units（服务层实际调用）:")
print("    abstain=%s code=%s reason=%s" % (v2.get("abstain"), v2.get("code"), v2.get("reason")))
print("    unknown_terms=%s" % (v2.get("unknown_terms"),))
print("    entities=%s" % (v2.get("entities"),))
print("    detail=%s" % (str(v2.get("detail"))[:200],))
print()
print("[3] corpus_units =", svc._corpus_units(con))