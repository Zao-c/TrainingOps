
# -*- coding: utf-8 -*-
"""P2 判据原型 v5：最长未知块（不要求自然边界，改用「整块语料不存在」）。"""
from __future__ import annotations
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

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

def blocks(q, df):
    raw=str(q); n=len(raw)
    bad=[False]*n
    for i in range(n-1):
        bg=raw[i:i+2]
        if not RET.CJK.fullmatch(bg): continue
        if RET.quality_score(bg)<=0: continue
        if df(bg)==0: bad[i]=True; bad[i+1]=True
    out=[]; i=0
    while i<n:
        if not bad[i]: i+=1; continue
        j=i
        while j<n and bad[j]: j+=1
        out.append(raw[i:j]); i=j
    return out

def metric(q,df):
    bs=blocks(q,df)
    return max([len(b) for b in bs] or [0]), bs

P2=["超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少","量子纠缠焊接机的脉冲频率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏","股票K线怎么看","核磁共振的原理",
    "5G基站的覆盖范围","区块链的共识机制"]
POS=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
     "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
     "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
POS2=["节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？",
      "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？",
      "前面说的那个『混合检索』我没跟上，它比单独一种检索强在哪儿？",
      "那个让静态模型动起来的组件，把工具拖进去以后要设成什么角色才继承工具属性？",
      "吸盘模块的信号连接一共接了几条线？","数控车床的对刀步骤和刀补怎么设置？",
      "这台机器人重复定位精度是正负多少毫米、最大负载多少公斤？"]
s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
df=DF(s)
for tag,qs in (("P2负例",P2),("Lead反向对照",POS),("口语正例",POS2)):
    print("="*80); print(tag)
    for q in qs:
        m,bs=metric(q,df)
        print("  max=%d  %-40s blocks=%s" % (m,q[:38],bs))
df.close()
