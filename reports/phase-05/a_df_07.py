
# -*- coding: utf-8 -*-
"""ABSTAIN-07 度量 v3：授权范围内 DF（与检索同源 scope_conditions）。"""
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

def ctx():
    return TrustedContext.from_session("u-m","student","TENANT-SYN",["C1-SYN"],"TRC-A","REQ-A")
def scope():
    return MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))
def svc():
    return RealLibraryRAGService(ctx(), db_path=REAL_DB, material_scope=scope(), query_mode="multipath")

class DF:
    def __init__(self, s):
        self.con = s._connect()
        self.frag, self.params = scope_conditions(s.material_scope, "d")
        self.cache = {}
    def __call__(self, tok):
        if tok in self.cache: return self.cache[tok]
        sql = ("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
               "join contexts c on c.doc_id=d.doc_id and c.unit_index=f.unit_index "
               "where assets_fts match ? and d.sensitive_status='SAFE' "
               "and d.extract_status='indexed' and d.source_root in ("
               + ",".join("?" for _ in AUTHORIZED_ROOTS) + ") " + self.frag)
        try:
            n = self.con.execute(sql, ('"%s"' % tok.replace('"','""'), *AUTHORIZED_ROOTS, *self.params)).fetchone()[0]
        except Exception as e:
            n = "ERR:"+str(e)[:60]
        self.cache[tok] = n
        return n
    def close(self): self.con.close()

def bigrams(q):
    keep=[]
    for t in RET._bigrams(q):
        if RET.quality_score(t)>0 and t not in keep: keep.append(t)
    return keep

def ents_of(q):
    out=[]
    for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", str(q)):
        t=t.strip("._+-")
        if len(t)>=2 and re.search(r"[0-9]",t) and t.lower() not in out: out.append(t.lower())
    return out

def analyze(s, q):
    plan = RET.build_multipath_plan(q)
    con = s._connect()
    try:
        _, sp = _scoped_sql(s.material_scope)
        rh = {}
        for r in plan["routes"]:
            rh[r["name"]] = s._route_rows(con, r["expr"], list(sp), 30) if r["expr"] else []
    finally:
        con.close()
    fused = RET.fuse_candidates(rh, fusion="rrf", exact_terms=plan["exact_match_terms"])
    reps = RET.dedupe_candidates(fused["hits"])["representatives"]
    con = s._connect(); texts=[]
    try:
        for h in reps:
            row = con.execute("select heading, body_text from contexts where doc_id=? and unit_index=?",
                              (h["doc_id"], h["unit_index"])).fetchone()
            if row: texts.append(((row[0] or "")+" "+(row[1] or "")).lower())
    finally: con.close()
    cand=" ".join(texts)
    d=DF(s); bs=bigrams(q)
    df={b:d(b) for b in bs}
    es=ents_of(q); edf={e:d(e) for e in es}
    d.close()
    zero=[b for b in bs if df[b]==0]
    return {"q":q[:44],"n_cand":len(reps),"n_big":len(bs),"n_df0":len(zero),
            "df0_frac":round(len(zero)/len(bs),3) if bs else None,
            "df0":zero,"df_hit":{b:df[b] for b in bs if b in cand},
            "df_miss":{b:df[b] for b in bs if b not in cand},
            "ents":es,"ent_df":edf,
            "ent_in_cand":{e:(re.search(r"(?<![0-9a-z])"+re.escape(e)+r"(?![0-9a-z])",cand) is not None) for e in es}}

CASES=[("N01","液氮杜瓦瓶的真空度多久返厂做一次检漏"),
 ("N02","这台设备 PLC 型号 S7-1500 固件升级步骤"),
 ("N03","HX-8800 焊接机器人的电流标定流程"),
 ("N04","ISO 13849 PLd 认证要走哪些流程"),
 ("N05","报警码 7A3F 伺服怎么复位"),
 ("P10036","报警码 10036 是什么意思怎么处理"),
 ("PLED","9V 电源点亮 LED，串的电阻压降按多少算"),
 ("PDIODE","二极管为什么只能单向导电"),
 ("PTEACH","示教器是什么"),
 ("Q07","节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？"),
 ("Q43","仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？"),
 ("Q55","前面说的那个『混合检索』我没跟上，它比单独一种检索强在哪儿？"),
 ("Q40","那个让静态模型动起来的组件，把工具拖进去以后要设成什么角色才继承工具属性？"),
 ("Q47","这台机器人重复定位精度是正负多少毫米、最大负载多少公斤？"),
 ("Q49","3D 打印机的喷头堵了，在这门课哪一页讲过怎么通？"),
 ("Q51","数控车床的对刀步骤和刀补怎么设置？")]
s=svc()
for tag,q in CASES:
    print("="*70); print(tag)
    print(json.dumps(analyze(s,q), ensure_ascii=False))
