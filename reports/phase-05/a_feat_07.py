
# -*- coding: utf-8 -*-
"""P2 判据原型 v6：特征网格搜索（在 phase-02/03 允许数据上）。

对每条查询计算一组可解释特征，然后搜索「正例零误拒」前提下负例拒答最多的规则。
"""
from __future__ import annotations
import itertools, json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql

class DF:
    def __init__(self,s):
        self.con=s._connect(); self.frag,self.params=scope_conditions(s.material_scope,"d"); self.cache={}
    def __call__(self,t):
        t=str(t)
        if t in self.cache: return self.cache[t]
        sql=("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
             "join contexts c on c.doc_id=d.doc_id and c.unit_index=f.unit_index "
             "where assets_fts match ? and d.sensitive_status='SAFE' and d.extract_status='indexed' "
             "and d.source_root in ("+",".join("?" for _ in AUTHORIZED_ROOTS)+") "+self.frag)
        v=self.con.execute(sql,('"%s"'%t.replace('"','""'),*AUTHORIZED_ROOTS,*self.params)).fetchone()[0]
        self.cache[t]=v; return v
    def close(self): self.con.close()

def cand_text(s,q):
    plan=RET.build_multipath_plan(q); con=s._connect()
    try:
        _,sp=_scoped_sql(s.material_scope); rh={}
        for r in plan["routes"]:
            rh[r["name"]]=s._route_rows(con,r["expr"],list(sp),30) if r["expr"] else []
    finally: con.close()
    fused=RET.fuse_candidates(rh,fusion="rrf",exact_terms=plan["exact_match_terms"])
    reps=RET.dedupe_candidates(fused["hits"])["representatives"]
    con=s._connect(); texts=[]
    try:
        for h in reps:
            row=con.execute("select heading,body_text from contexts where doc_id=? and unit_index=?",
                            (h["doc_id"],h["unit_index"])).fetchone()
            if row: texts.append(((row[0] or "")+" "+(row[1] or "")).lower())
    finally: con.close()
    return " ".join(texts)

def features(q,df,cand):
    raw=str(q)
    bigs=[b for b in RET._bigrams(raw) if RET.CJK.fullmatch(b) and RET.quality_score(b)>0]
    bigs=list(dict.fromkeys(bigs))
    dfv={b:df(b) for b in bigs}
    cov={b:(b in cand) for b in bigs}
    # 未知块（DF=0 bigram 连续）
    n=len(raw); bad=[False]*n
    for i in range(n-1):
        bg=raw[i:i+2]
        if not RET.CJK.fullmatch(bg): continue
        if RET.quality_score(bg)<=0: continue
        if dfv.get(bg,0)==0: bad[i]=True; bad[i+1]=True
    blocks=[];i=0
    while i<n:
        if not bad[i]: i+=1; continue
        j=i
        while j<n and bad[j]: j+=1
        blocks.append((raw[i:j],i,j)); i=j
    def both(bl):
        _seg, start, end = bl
        L = (start==0) or (not RET.CJK.fullmatch(raw[start-1])) or RET.quality_score(raw[start-1:start+1])<=0
        R = (end>=n) or (not RET.CJK.fullmatch(raw[end])) or RET.quality_score(raw[end-1:end+1])<=0
        return L and R
    return {
      "n_content": len(bigs),
      "n_df0": sum(1 for b in bigs if dfv[b]==0),
      "max_block": max([len(b[0]) for b in blocks] or [0]),
      "max_block_both": max([len(b[0]) for b in blocks if both(b)] or [0]),
      "n_uncovered": sum(1 for b in bigs if not cov[b]),
      "uncov_ratio": round(sum(1 for b in bigs if not cov[b])/len(bigs),3) if bigs else 0.0,
      # 只统计「罕见」内容 bigram（DF<=RARE）的覆盖
      "rare_n": sum(1 for b in bigs if 0<dfv[b]<=50),
      "rare_uncov": sum(1 for b in bigs if 0<dfv[b]<=50 and not cov[b]),
      "df0_uncov": sum(1 for b in bigs if dfv[b]==0 and not cov[b]),
    }

def load():
    rows=[]
    for p in ["evaluations/phase-02/rag_quality_golden.jsonl","evaluations/phase-03/rag_quality_golden.jsonl"]:
        for line in open(p,encoding="utf-8"):
            line=line.strip()
            if line: rows.append(json.loads(line))
    seen=set(); out=[]
    for r in rows:
        if r["id"] in seen: continue
        seen.add(r["id"]); out.append(r)
    return out

s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
df=DF(s)
rows=load()
data=[]
for r in rows:
    cand=cand_text(s,r["query"])
    f=features(r["query"],df,cand)
    f["id"]=r["id"]; f["rel"]=r["relevance"]; f["q"]=r["query"][:30]
    data.append(f)
df.close()
json.dump(data, open("reports/phase-05/a_feat_07.json","w",encoding="utf-8"), ensure_ascii=False, indent=1)
pos=[d for d in data if d["rel"]=="positive"]; neg=[d for d in data if d["rel"]!="positive"]
print("pos=%d neg=%d" % (len(pos),len(neg)))
print("POS 特征范围: max_block=%s max_block_both=%s uncov_ratio=%.2f..%.2f rare_uncov=%s" % (
    sorted(set(d["max_block"] for d in pos)), sorted(set(d["max_block_both"] for d in pos)),
    min(d["uncov_ratio"] for d in pos), max(d["uncov_ratio"] for d in pos),
    sorted(set(d["rare_uncov"] for d in pos))))
print("NEG 特征: ")
for d in neg: print("   ", d["id"], d["max_block"], d["max_block_both"], d["uncov_ratio"], d["rare_uncov"], d["df0_uncov"], d["q"])
print("POS 里 max_block_both>=3:", [(d["id"],d["max_block_both"],d["q"]) for d in pos if d["max_block_both"]>=3])
print("POS 里 max_block>=4:", [(d["id"],d["max_block"],d["q"]) for d in pos if d["max_block"]>=4])
