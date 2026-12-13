"""核查：共享文档 doc_df530d4ea4f229c3 为何 C1 在 /api/rag/library 看不到。

直接走 Library.search_contexts（真实实现），分 safe_only 与 scope 组合，
并查该文档的 sensitive_status / extract_status。
"""
from __future__ import annotations
import json, os, shutil, sys, tempfile, sqlite3
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.authz.scope import MaterialScope
from src.library.search import Library

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")
SHARED = "doc_df530d4ea4f229c3"

tmp = tempfile.mkdtemp(prefix="sharedchk-")
lib = os.path.join(tmp, "lib.db")
shutil.copy2(LIB, lib)

con = sqlite3.connect("file:" + lib + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row
doc = con.execute("select doc_id, course_code, sensitive_status, extract_status,"
                  " rel_path, source_root, slide_count, page_count from documents"
                  " where doc_id=?", (SHARED,)).fetchone()
out = {"shared_doc": dict(doc) if doc else None}
n_ctx = con.execute("select count(*) from contexts where doc_id=?", (SHARED,)).fetchone()[0]
out["n_contexts"] = n_ctx
out["sample_contexts"] = [dict(r) for r in con.execute(
    "select unit_index, heading, substr(body_text,1,60) t from contexts where doc_id=? limit 3",
    (SHARED,))]
con.close()

ms_c1 = MaterialScope(class_ids=("C1-SYN",),
                      course_codes=("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"),
                      doc_ids=(), shared_doc_ids=(SHARED, "doc_public_sample_001"))
ms_c2 = MaterialScope(class_ids=("C2-SYN",), course_codes=("ROB-OP",),
                      doc_ids=("doc_4c9041c572140bdc",),
                      shared_doc_ids=(SHARED, "doc_public_sample_001"))

libobj = Library(lib)
try:
    probes = {}
    for who, ms in (("C1", ms_c1), ("C2", ms_c2)):
        for safe in (True, False):
            for q in ("电子技术", "讲稿", "二极管", "第1周"):
                try:
                    hits = libobj.search_contexts(q, limit=20, safe_only=safe, material_scope=ms)
                    ids = sorted({h.doc_id for h in hits})
                    probes["%s|safe=%s|%s" % (who, safe, q)] = {
                        "n": len(hits), "shared_hit": SHARED in ids,
                        "doc_ids": ids[:6]}
                except Exception as e:
                    probes["%s|safe=%s|%s" % (who, safe, q)] = {"error": str(e)}
    out["probes"] = probes
    # 直接按 doc_id 取该文档的 contexts（绕过 FTS）
    try:
        direct = libobj.contexts_for_doc(SHARED) if hasattr(libobj, "contexts_for_doc") else None
        out["has_contexts_for_doc_api"] = hasattr(libobj, "contexts_for_doc")
    except Exception as e:
        out["direct_error"] = str(e)
finally:
    libobj.close()

with open(os.path.join(EVID, "shared-doc-diag.json"), "w", encoding="utf-8") as fh:
    json.dump(out, fh, ensure_ascii=False, indent=2)
print(json.dumps(out, ensure_ascii=False, indent=2)[:5000])
shutil.rmtree(tmp, ignore_errors=True)
