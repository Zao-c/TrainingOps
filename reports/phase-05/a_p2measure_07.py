
# -*- coding: utf-8 -*-
"""ABSTAIN-07 P2 测量：查询「具体限定词」被候选证据覆盖的真实比例。

思路：内容 bigram 按其在授权库中的 DF 分为
  * 通用词（DF 很大）：主题相关就会命中，不能作为证据充分性的依据
  * 具体词（DF 较小）：型号/术语/限定语，必须被候选正文真实覆盖
统计「具体词覆盖率」，找出能同时满足：
  P2 负例（超导磁悬浮车间/反重力推进器/量子计算机退相干）应低
  正常问句（含口语改写）应高
"""
from __future__ import annotations
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql

class DF:
    def __init__(self, s):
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

def cand_text(s, q, mode):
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

def analyze(s,q,df):
    cand=cand_text(s,q,"multipath")
    bigs=[]
    for b in RET._bigrams(q):
        if RET.CJK.fullmatch(b) and RET.quality_score(b)>0 and b not in bigs: bigs.append(b)
    info=[(b, df(b), b in cand) for b in bigs]
    return info

P2=["超导磁悬浮车间的安全距离是多少",
    "反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少",
    "量子纠缠焊接机的脉冲频率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏"]
POS=["示教器是什么","二极管为啥只能一个方向通电",
     "9V 电源点亮 LED 压降按多少算","报警码 10036 是什么意思",
     "整流滤波稳压电路的作用","工件坐标系如何标定",
     "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
POS2=["节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？",
      "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？",
      "前面说的那个『混合检索』我没跟上，它比单独一种检索强在哪儿？",
      "那个让静态模型动起来的组件，把工具拖进去以后要设成什么角色才继承工具属性？",
      "吸盘模块的信号连接一共接了几条线？"]
s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
df=DF(s)
for tag,qs in (("P2负例",P2),("Lead反向对照",POS),("phase02/03口语正例",POS2)):
    print("="*78); print(tag)
    for q in qs:
        info=analyze(s,q,df)
        # 具体词：DF 较小（<= SPEC_T）
        for SPEC_T in (10,30,60):
            spec=[(b,d,c) for b,d,c in info if d<=SPEC_T]
            cov=sum(1 for b,d,c in spec if c)
            print("  SPEC<=%-3d spec=%2d cov=%2d ratio=%.2f | %s" % (
                SPEC_T,len(spec),cov,(cov/len(spec) if spec else 1.0),q[:34]))
        print("     明细:", [(b,d,c) for b,d,c in info])
df.close()
