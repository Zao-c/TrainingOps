"""确认：C1 看不到共享文档是「被同课程其它文档挤出 top-k」还是「授权过滤掉」。"""
from __future__ import annotations
import json, os, shutil, sqlite3, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.authz.scope import MaterialScope
from src.library.search import Library

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")
SHARED = "doc_df530d4ea4f229c3"

tmp = tempfile.mkdtemp(prefix="shared2-")
lib = os.path.join(tmp, "lib.db")
shutil.copy2(LIB, lib)
out = {}
con = sqlite3.connect("file:" + lib + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row
try:
    out["shared_doc_course"] = con.execute(
        "select course_code from documents where doc_id=?", (SHARED,)).fetchone()[0]
    out["elec_safe_indexed_docs_C1"] = con.execute(
        "select count(*) from documents where course_code='ELEC'"
        " and sensitive_status='SAFE' and extract_status='indexed'").fetchone()[0]
    out["elec_safe_indexed_docs_total"] = con.execute(
        "select count(*) from documents where course_code='ELEC'").fetchone()[0]
    # 该共享文档在 FTS 里对「讲稿」是否有命中
    out["shared_fts_hits_for_jiangao"] = con.execute(
        "select count(*) from assets_fts where assets_fts match ? and doc_id=?",
        ('"讲稿"', SHARED)).fetchone()[0]
finally:
    con.close()

ms_c1 = MaterialScope(class_ids=("C1-SYN",),
                      course_codes=("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"),
                      doc_ids=(), shared_doc_ids=(SHARED, "doc_public_sample_001"))
libobj = Library(lib)
try:
    # 用大 limit 看共享文档是否最终会出现（证明是 top-k 截断而非授权过滤）
    for lim in (20, 200, 2000):
        hits = libobj.search_contexts("讲稿", limit=lim, safe_only=True, material_scope=ms_c1)
        ids = [h.doc_id for h in hits]
        out["C1_jiangao_limit_%d" % lim] = {
            "n": len(hits), "shared_present": SHARED in ids,
            "shared_positions": [i for i, d in enumerate(ids) if d == SHARED][:5]}
    # 精确短语：该文档独有措辞
    for q in ("Week01_电子技术_电子专业_V2.2", "KCL_KVL", "教师自己预习"):
        try:
            hits = libobj.search_contexts(q, limit=20, safe_only=True, material_scope=ms_c1)
            out["C1_precise_%s" % q] = {"n": len(hits),
                                        "shared_present": any(h.doc_id == SHARED for h in hits)}
        except Exception as e:
            out["C1_precise_%s" % q] = {"error": str(e)}
finally:
    libobj.close()
with open(os.path.join(EVID, "shared-doc-topk.json"), "w", encoding="utf-8") as fh:
    json.dump(out, fh, ensure_ascii=False, indent=2)
print(json.dumps(out, ensure_ascii=False, indent=2))
shutil.rmtree(tmp, ignore_errors=True)
