# -*- coding: utf-8 -*-
"""全量判据影响面盘点：在允许数据上，逐条计算 novel-span 判定与是否被误拒。

数据（允许=非盲测）：phase-02/03 黄金集、phase-05 dev/val、round20 开发集。
禁止：rag_round07_blind.* / rag_round06_blind.*（冻结盲测）。
"""
import os, sys, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

DB = os.path.join(ROOT, "assets", "real", "library.db")
SCOPE = MaterialScope(course_codes=("ELEC", "RAG-V1", "ROB-OP", "PLAN-918", "ROB-OFL"))
svc = RealLibraryRAGService(
    TrustedContext.from_session("u", "student", "TENANT-SYN", ["C1-SYN"], "T", "R"),
    db_path=DB, material_scope=SCOPE)
con = svc._connect()
df = svc._evidence_df_probe(con)

os.makedirs(os.path.join(ROOT, "reports", "phase-01"), exist_ok=True)

def queries_from(path):
    out = []
    if not os.path.exists(path): return out
    with open(path, encoding="utf-8") as fh:
        txt = fh.read().strip()
    if txt.startswith("["):
        data = json.loads(txt)
    else:
        data = [json.loads(l) for l in txt.splitlines() if l.strip()]
    for d in data:
        for s in d.get("subs") or []:
            q = s.get("sub_query") or ""
            if q: out.append((d.get("id"), s.get("sub_id"), q))
        q = d.get("query") or d.get("question") or ""
        if q and not d.get("subs"): out.append((d.get("id"), "S1", q))
    return out

FILES = [
    ("phase-02/rag_quality_golden.jsonl", os.path.join(ROOT,"evaluations","phase-02","rag_quality_golden.jsonl")),
    ("phase-03/rag_quality_golden.jsonl", os.path.join(ROOT,"evaluations","phase-03","rag_quality_golden.jsonl")),
    ("phase-05/dev", os.path.join(ROOT,"evaluations","phase-05","rag_round07_dev.jsonl")),
    ("phase-05/val", os.path.join(ROOT,"evaluations","phase-05","rag_round07_val.jsonl")),
    ("round20/dev", os.path.join(ROOT,"evaluations","round20","round20_multi_question.jsonl")),
]

rows = []
for name, p in FILES:
    qs = queries_from(p)
    print("%-42s %d subqueries" % (name, len(qs)))
    for sid, sub, q in qs:
        spans = RET.find_novel_term_spans(q, corpus_df=df)
        rows.append({"set": name, "id": sid, "sub": sub, "q": q, "spans": spans})

n = len(rows)
hit = [r for r in rows if r["spans"]]
print("\n总子问句 %d，当前 novel-span 命中 %d (%.1f%%)" % (n, len(hit), 100.0*len(hit)/max(n,1)))
for r in hit:
    print("  %-16s %-8s spans=%-22r %s" % (r["id"], r["sub"], r["spans"], r["q"][:52]))
with open(os.path.join(ROOT,"reports","phase-01","round21e-b-novel-inventory.json"),"w",encoding="utf-8") as fh:
    json.dump(rows, fh, ensure_ascii=False, indent=1)
print("-> reports/phase-01/round21e-b-novel-inventory.json")
