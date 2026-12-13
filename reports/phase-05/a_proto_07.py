
# -*- coding: utf-8 -*-
"""ABSTAIN-07 规则原型（teammate-a）：在 phase-02/03 全量上验证判据，先不落库改代码。

核心判据（通用、可解释、不查表）：
  R1 硬实体缺失：查询里含数字的 ASCII 型号/报警码，在授权库中 DF=0
     -> NO_AUTHORIZED_EVIDENCE（库里根本没有这个型号/报警码）
  R2 未知术语：查询中「DF=0 且内部任何 bigram 都 DF=0」的连续片段长度 >= 4
     -> NO_AUTHORIZED_EVIDENCE（库里完全没有这个核心术语）
     （跨词碎片如「案任务标」内部含已知 bigram「任务」，不算未知术语）
  R3 实体未被候选支撑：硬实体在库中存在（DF>0），但候选正文没有它
     -> INSUFFICIENT_EVIDENCE（有相关资料但不足以支撑该型号的具体结论）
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
MIN_UNKNOWN_TERM = 4

def ctx():
    return TrustedContext.from_session("u-m","student","TENANT-SYN",["C1-SYN"],"TRC-A","REQ-A")
def scope():
    return MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))

class Probe:
    def __init__(self, s):
        self.con = s._connect()
        self.frag, self.params = scope_conditions(s.material_scope, "d")
        self.cache = {}
        self.n = 0
    def df(self, tok):
        if tok in self.cache: return self.cache[tok]
        sql = ("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
               "join contexts c on c.doc_id=d.doc_id and c.unit_index=f.unit_index "
               "where assets_fts match ? and d.sensitive_status='SAFE' "
               "and d.extract_status='indexed' and d.source_root in ("
               + ",".join("?" for _ in AUTHORIZED_ROOTS) + ") " + self.frag)
        self.n += 1
        v = self.con.execute(sql, ('"%s"' % tok.replace('"','""'), *AUTHORIZED_ROOTS, *self.params)).fetchone()[0]
        self.cache[tok] = v
        return v
    def close(self): self.con.close()

def hard_entities(q):
    out=[]
    for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", str(q)):
        t=t.strip("._+-")
        if len(t)>=2 and re.search(r"[0-9]",t) and t.lower() not in out: out.append(t.lower())
    return out

def word_in(ent, text):
    return re.search(r"(?<![0-9a-z])"+re.escape(ent)+r"(?![0-9a-z])", text) is not None

def unknown_terms(q, cand, p):
    """返回 (未知术语列表, 全部未知run)。未知术语 = 连续 DF=0 片段且内部无已知 bigram。"""
    raw=str(q)
    bad=[False]*len(raw)
    for i in range(len(raw)-1):
        bg=raw[i:i+2]
        if not RET.CJK.fullmatch(bg): continue
        if RET.quality_score(bg)<=0: continue
        if bg in cand: continue
        if p.df(bg)==0:
            bad[i]=True; bad[i+1]=True
    runs=[]; i=0
    while i<len(raw):
        if bad[i]:
            j=i
            while j<len(raw) and bad[j]: j+=1
            seg=raw[i:j]
            if RET.CJK.fullmatch(seg) and len(seg)>=2: runs.append(seg)
            i=j
        else: i+=1
    terms=[]
    for seg in runs:
        inner=[seg[k:k+2] for k in range(len(seg)-1)]
        known=[b for b in inner if b in cand or p.df(b)>0]
        if not known: terms.append(seg)
    return terms, runs

def verdict(s, q):
    plan=RET.build_multipath_plan(q)
    con=s._connect()
    try:
        _, sp=_scoped_sql(s.material_scope)
        rh={}
        for r in plan["routes"]:
            rh[r["name"]]=s._route_rows(con, r["expr"], list(sp), 30) if r["expr"] else []
    finally: con.close()
    fused=RET.fuse_candidates(rh, fusion="rrf", exact_terms=plan["exact_match_terms"])
    reps=RET.dedupe_candidates(fused["hits"])["representatives"]
    con=s._connect(); texts=[]
    try:
        for h in reps:
            row=con.execute("select heading, body_text from contexts where doc_id=? and unit_index=?",
                            (h["doc_id"],h["unit_index"])).fetchone()
            if row: texts.append(((row[0] or "")+" "+(row[1] or "")).lower())
    finally: con.close()
    cand=" ".join(texts)
    p=Probe(s)
    ents=hard_entities(q)
    ent_df={e:p.df(e) for e in ents}
    ent_in={e:word_in(e,cand) for e in ents}
    terms,runs=unknown_terms(q,cand,p)
    p.close()
    v={"n_cand":len(reps),"ents":ents,"ent_df":ent_df,"ent_in":ent_in,
       "unknown_terms":terms,"runs":runs,"probes":p.n}
    if not reps: return "NO_AUTHORIZED_EVIDENCE","NO_CANDIDATES",v
    absent=[e for e in ents if ent_df[e]==0]
    if absent: return "NO_AUTHORIZED_EVIDENCE","ENTITY_NOT_IN_CORPUS",{**v,"detail":absent}
    long_terms=[t for t in terms if len(t)>=MIN_UNKNOWN_TERM]
    if long_terms: return "NO_AUTHORIZED_EVIDENCE","TERM_NOT_IN_CORPUS",{**v,"detail":long_terms}
    unbacked=[e for e in ents if ent_df[e]>0 and not ent_in[e]]
    if unbacked: return "INSUFFICIENT_EVIDENCE","ENTITY_NOT_IN_CANDIDATES",{**v,"detail":unbacked}
    return "HAS_EVIDENCE","-",v

def main():
    s=RealLibraryRAGService(ctx(), db_path=REAL_DB, material_scope=scope(), query_mode="multipath")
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
                    "q":r["query"][:40],"terms":v.get("unknown_terms"),
                    "absent":v.get("detail") if code=="ENTITY_NOT_IN_CORPUS" else None})
    print("== 被判拒答的正例（回归风险）==")
    bad=[x for x in out if x["rel"]=="positive" and x["reason"]!="HAS_EVIDENCE"]
    for x in bad: print(json.dumps(x,ensure_ascii=False))
    print("positives:",len([x for x in out if x["rel"]=="positive"]),"误拒:",len(bad))
    print("== 负例/不可答 ==")
    for x in out:
        if x["rel"]!="positive": print(json.dumps(x,ensure_ascii=False))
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
        print(tag, verdict(s,q)[:2], json.dumps(verdict(s,q)[2].get("unknown_terms"),ensure_ascii=False))
main()
