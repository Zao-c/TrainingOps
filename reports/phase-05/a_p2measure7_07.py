
# -*- coding: utf-8 -*-
"""P2 判据原型 v7：未知块 + 「块内是否可被已知词拼出」+ 语料整块存在性。

对每个未知块（DF=0 bigram 连续段），判断它是不是「真新词」：
  * 若块内存在任意 2 字子串在语料中存在（DF>0）-> 该块是跨词拼接，不算新词
  * 若块内所有 2 字子串 DF 都是 0 -> 真新词
判据：存在「真新词块」且长度>=4 -> 库外实体 -> 拒答
"""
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

def novel_blocks(q, df):
    raw=str(q); n=len(raw)
    bad=[False]*n
    for i in range(n-1):
        bg=raw[i:i+2]
        if not RET.CJK.fullmatch(bg): continue
        if RET.quality_score(bg)<=0: continue
        if df(bg)==0: bad[i]=True; bad[i+1]=True
    blocks=[];i=0
    while i<n:
        if not bad[i]: i+=1; continue
        j=i
        while j<n and bad[j]: j+=1
        seg=raw[i:j]
        # 真新词：块内所有 bigram 都 DF=0（本就被 bad 标记保证），
        # 再看是否有更长子串在语料中存在（如 3 字子串）
        exists_longer = any(df(seg[a:a+L])>0 for L in range(3, len(seg)+1) for a in range(0, len(seg)-L+1)) if len(seg)>=3 else False
        blocks.append({"seg":seg,"len":len(seg),"exists_longer":exists_longer})
        i=j
    return blocks

P2=["超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少","量子纠缠焊接机的脉冲频率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏","股票K线怎么看","核磁共振的原理",
    "5G基站的覆盖范围","区块链的共识机制"]
POS=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
     "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
     "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
POS2=["节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？",
      "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？",
      "那个把两路检索结果排名合并起来的融合方法，打分公式是啥？",
      "向量检索和关键词检索各自擅长什么，为什么要把它们凑一块儿用？",
      "末端执行器那块儿，主盘装在机器人手腕、工具盘装在工具上，这套东西中文叫什么装置？",
      "码垛工作站的教案任务标题里，动态夹具和 Pick&Place 是哪个任务？",
      "继电器接了控制信号却死活不动，电源12V、控制端还测到5V，先查哪儿？",
      "吸盘模块的信号连接一共接了几条线？","数控车床的对刀步骤和刀补怎么设置？"]
s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
df=DF(s)
for tag,qs in (("P2负例",P2),("Lead反向对照",POS),("口语正例",POS2)):
    print("="*80); print(tag)
    for q in qs:
        bl=novel_blocks(q,df)
        novel=[b for b in bl if not b["exists_longer"] and b["len"]>=4]
        print("  novel4=%-28s %-38s blocks=%s" % (novel,q[:36],
              [(b["seg"],b["len"],b["exists_longer"]) for b in bl]))
df.close()
