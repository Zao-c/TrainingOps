
# -*- coding: utf-8 -*-
"""ABSTAIN-07 判据 v3：未知术语必须两端都是「自然边界」。

自然边界 = 句首/句尾/非 CJK 字符/相邻 bigram 的 quality_score==0（功能字）。
被已知 bigram 从两侧夹住的连续未知片段只是跨词碎片，不算库外术语。
"""
from __future__ import annotations
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO, "assets", "real", "library.db")
MIN_TERM_LEN = 4

def ctx():
    return TrustedContext.from_session("u-m","student","TENANT-SYN",["C1-SYN"],"TRC-A","REQ-A")
def scope():
    return MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))

class Probe:
    def __init__(self,s):
        self.con=s._connect(); self.frag,self.params=scope_conditions(s.material_scope,"d"); self.cache={}
    def df(self,tok):
        if tok in self.cache: return self.cache[tok]
        sql=("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
             "join contexts c on c.doc_id=d.doc_id and c.unit_index=f.unit_index "
             "where assets_fts match ? and d.sensitive_status='SAFE' and d.extract_status='indexed' "
             "and d.source_root in ("+",".join("?" for _ in AUTHORIZED_ROOTS)+") "+self.frag)
        v=self.con.execute(sql,('"%s"'%tok.replace('"','""'),*AUTHORIZED_ROOTS,*self.params)).fetchone()[0]
        self.cache[tok]=v; return v
    def close(self): self.con.close()

def hard_entities(q):
    out=[]
    for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.+-]*",str(q)):
        t=t.strip("._+-")
        if len(t)>=2 and re.search(r"[0-9]",t) and t.lower() not in out: out.append(t.lower())
    return out

def word_in(e,text): return re.search(r"(?<![0-9a-z])"+re.escape(e)+r"(?![0-9a-z])",text) is not None

def unknown_terms(q,p,min_len=MIN_TERM_LEN):
    raw=str(q); n=len(raw)
    # 每个字符是否被「DF=0 且质量合格」的 CJK bigram 覆盖
    bad=[False]*n
    for i in range(n-1):
        bg=raw[i:i+2]
        if not RET.CJK.fullmatch(bg): continue
        if RET.quality_score(bg)<=0: continue
        if p.df(bg)==0: bad[i]=True; bad[i+1]=True
    terms=[]; i=0
    while i<n:
        if not bad[i]: i+=1; continue
        j=i
        while j<n and bad[j]: j+=1
        seg=raw[i:j]
        start, end = i, j
        # 左边界：句首 / 非 CJK / 相邻 bigram 质量=0（功能字）
        if start==0 or not RET.CJK.fullmatch(raw[start-1]):
            left_ok=True
        else:
            lb=raw[start-1:start+1]
            left_ok = RET.quality_score(lb)<=0
        # 右边界：句尾 / 非 CJK / 相邻 bigram 质量=0
        if end>=n or not RET.CJK.fullmatch(raw[end]):
            right_ok=True
        else:
            rb=raw[end-1:end+1]
            right_ok = RET.quality_score(rb)<=0
        if RET.CJK.fullmatch(seg) and len(seg)>=min_len and left_ok and right_ok:
            terms.append(seg)
        i=j
    return terms

def verdict(s,q):
    plan=RET.build_multipath_plan(q)
    con=s._connect()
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
            row=con.execute("select heading, body_text from contexts where doc_id=? and unit_index=?",
                            (h["doc_id"],h["unit_index"])).fetchone()
            if row: texts.append(((row[0] or "")+" "+(row[1] or "")).lower())
    finally: con.close()
    cand=" ".join(texts)
    p=Probe(s); ents=hard_entities(q)
    ent_df={e:p.df(e) for e in ents}; ent_in={e:word_in(e,cand) for e in ents}
    terms=unknown_terms(q,p); p.close()
    v={"n_cand":len(reps),"ents":ents,"ent_df":ent_df,"ent_in":ent_in,"terms":terms}
    if not reps: return "NO_AUTHORIZED_EVIDENCE","NO_CANDIDATES",v
    absent=[e for e in ents if ent_df[e]==0]
    if absent: return "NO_AUTHORIZED_EVIDENCE","ENTITY_NOT_IN_CORPUS",{**v,"detail":absent}
    if terms: return "NO_AUTHORIZED_EVIDENCE","TERM_NOT_IN_CORPUS",{**v,"detail":terms}
    unbacked=[e for e in ents if ent_df[e]>0 and not ent_in[e]]
    if unbacked: return "INSUFFICIENT_EVIDENCE","ENTITY_NOT_IN_CANDIDATES",{**v,"detail":unbacked}
    return "HAS_EVIDENCE","-",v

def main():
    s=RealLibraryRAGService(ctx(),db_path=REAL_DB,material_scope=scope(),query_mode="multipath")
    rows=[]
    for pth in ["evaluations/phase-02/rag_quality_golden.jsonl","evaluations/phase-03/rag_quality_golden.jsonl"]:
        for line in open(pth,encoding="utf-8"):
            line=line.strip()
            if line: rows.append(json.loads(line))
    seen=set(); out=[]
    for r in rows:
        if r["id"] in seen: continue
        seen.add(r["id"])
        reason,code,v=verdict(s,r["query"])
        out.append({"id":r["id"],"rel":r["relevance"],"reason":reason,"code":code,
                    "q":r["query"][:38],"detail":v.get("detail")})
    pos=[x for x in out if x["rel"]=="positive"]; neg=[x for x in out if x["rel"]!="positive"]
    bad=[x for x in pos if x["reason"]!="HAS_EVIDENCE"]
    print("POSITIVES:",len(pos)," 误拒:",len(bad))
    for x in bad: print("  误拒:",json.dumps(x,ensure_ascii=False))
    print("NEG/UNANS:",len(neg)," 正确拒答:",len([x for x in neg if x["reason"]!="HAS_EVIDENCE"]))
    for x in neg: print("  ",json.dumps(x,ensure_ascii=False))
    print("== 探针 ==")
    for tag,q in [("N01","液氮杜瓦瓶的真空度多久返厂做一次检漏"),
                  ("N02","这台设备 PLC 型号 S7-1500 固件升级步骤"),
                  ("N03","HX-8800 焊接机器人的电流标定流程"),
                  ("N04","ISO 13849 PLd 认证要走哪些流程"),
                  ("N05","报警码 7A3F 伺服怎么复位"),
                  ("P10036","报警码 10036 是什么意思怎么处理"),
                  ("PLED","9V 电源点亮 LED，串的电阻压降按多少算"),
                  ("PDIODE","二极管为什么只能单向导电"),
                  ("PTEACH","示教器是什么")]:
        rr,cc,v=verdict(s,q); print("  ",tag,rr,cc,json.dumps(v.get("detail"),ensure_ascii=False))
main()
