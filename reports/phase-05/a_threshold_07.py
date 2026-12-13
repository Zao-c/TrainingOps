
# -*- coding: utf-8 -*-
"""ABSTAIN-07 阈值测量（teammate-a）：在 phase-02/03 允许数据上测真实分布。"""
from __future__ import annotations
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO, "assets", "real", "library.db")

def ctx():
    return TrustedContext.from_session("u-m", "student", "TENANT-SYN", ["C1-SYN"], "TRC-A", "REQ-A")
def scope():
    return MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))
def svc():
    return RealLibraryRAGService(ctx(), db_path=REAL_DB, material_scope=scope(), query_mode="multipath")

TOK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")
def hard_entities(q):
    out=[]
    for t in TOK.findall(str(q)):
        t=t.strip("._+-")
        if len(t)<2: continue
        if not re.search(r"[0-9]", t): continue
        if t.lower() not in out: out.append(t.lower())
    return out

def content_bigrams(q):
    keep=[]
    for t in RET._bigrams(q):
        if RET.quality_score(t)>0 and t not in keep: keep.append(t)
    return keep

def word_in(ent, text):
    return re.search(r"(?<![0-9a-z])"+re.escape(ent)+r"(?![0-9a-z])", text) is not None

def measure(q):
    s=svc(); res=s.search(q,"TV-SYN-001",5,multipath=True)
    con=s._connect()
    texts=[]
    try:
        for c in res["citations"]:
            row=con.execute("select heading,body_text from contexts where doc_id=? and unit_index=?",
                            (c["doc_id"],c["unit_index"])).fetchone()
            if row: texts.append(((row[0] or "")+" "+(row[1] or "")).lower())
    finally:
        con.close()
    cand=" ".join(texts)
    ents=hard_entities(q); bigs=content_bigrams(q)
    ent_c={e: word_in(e,cand) for e in ents}
    big_hit={b:(b in cand) for b in bigs}
    return {
      "resolved":res["resolved"], "n":len(res["citations"]),
      "ents":ents, "ent_hit":ent_c, "n_ent":len(ents),
      "n_ent_hit":sum(ent_c.values()),
      "bigs":len(bigs), "big_hit":sum(big_hit.values()),
      "cov": round(sum(big_hit.values())/len(bigs),3) if bigs else None,
      "miss_bigs":[b for b in bigs if not big_hit[b]],
    }

def main():
    rows=[]
    for p in ["evaluations/phase-02/rag_quality_golden.jsonl","evaluations/phase-03/rag_quality_golden.jsonl"]:
        for line in open(p,encoding="utf-8"):
            line=line.strip()
            if line: rows.append(json.loads(line))
    print("total rows:",len(rows))
    pos=[];neg=[]
    for r in rows:
        m=measure(r["query"])
        rec={"id":r["id"],"rel":r["relevance"],"split":r.get("split"),"q":r["query"][:60],**m}
        (pos if r["relevance"]=="positive" else neg).append(rec)
    print("== POSITIVE n=%d =="%len(pos))
    for r in pos:
        print(json.dumps(r,ensure_ascii=False))
    print("== NEG/UNANS n=%d =="%len(neg))
    for r in neg:
        print(json.dumps(r,ensure_ascii=False))
    # 分布
    pc=[r["cov"] for r in pos if r["cov"] is not None]
    print("POS cov min/median/max:", min(pc), sorted(pc)[len(pc)//2], max(pc))
    print("POS n_ent_hit distribution:", sorted(set(r["n_ent_hit"] for r in pos)))
    print("POS with ents:", [(r["id"],r["ents"],r["n_ent_hit"]) for r in pos if r["ents"]])
main()
