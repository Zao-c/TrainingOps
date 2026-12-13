
# -*- coding: utf-8 -*-
"""P2 测量 v3：以授权语料为词典的贪心切分覆盖率。

对查询每个 CJK 连续段，贪心找「最长且语料中存在（DF>0）的前缀」作为已知词，
找不到就以 1 字为未覆盖，继续。统计：
  * uncovered_ratio = 未覆盖字数 / 段长
  * max_uncovered_run = 最长连续未覆盖字数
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

def segment(run, df, maxlen=8):
    """贪心最长匹配；返回 (uncovered_positions, known_terms)。"""
    i=0; n=len(run); unc=[False]*n; known=[]
    while i<n:
        best=0
        for L in range(min(maxlen,n-i),1,-1):
            if df(run[i:i+L])>0:
                best=L; break
        if best:
            known.append(run[i:i+best]); i+=best
        else:
            unc[i]=True; i+=1
    return unc, known

def runs_of(q): return [r for r in RET.CJK.findall(str(q)) if len(r)>=2]

def stats(q, df):
    out=[]
    for run in runs_of(q):
        unc,known=segment(run,df)
        mx=0; cur=0
        for u in unc:
            cur = cur+1 if u else 0
            mx=max(mx,cur)
        out.append({"run":run,"len":len(run),"uncovered":sum(unc),
                    "ratio":round(sum(unc)/len(run),3),"max_run":mx,"known":known})
    return out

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
      "吸盘模块的信号连接一共接了几条线？",
      "数控车床的对刀步骤和刀补怎么设置？"]
s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
df=DF(s)
for tag,qs in (("P2负例",P2),("Lead反向对照",POS),("口语正例",POS2)):
    print("="*80); print(tag)
    for q in qs:
        st=stats(q,df)
        mx=max(x["max_run"] for x in st); rt=max(x["ratio"] for x in st)
        print("  max_run=%d ratio=%.2f | %s" % (mx,rt,q[:40]))
        for x in st:
            if x["max_run"]>=2 or x["ratio"]>0.3:
                print("      ", x["run"], "known=",x["known"], "unc_ratio=",x["ratio"],"max_run=",x["max_run"])
df.close()
