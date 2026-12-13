
# -*- coding: utf-8 -*-
"""P2 判据原型 v15：整串不存在 + 无法被真实子短语覆盖。

对主语短语：
  * whole_df>0 -> 语料里有这个概念 -> 不拒答
  * whole_df==0 且长度>=4：
      尝试用「长度 2..len-1 的真实短语」覆盖整串（贪心，不重叠，允许部分）
      coverage = 被真实短语覆盖的字数 / 总字数
      * coverage >= 0.6 -> 是真实概念的组合（整流滤波稳压电路）-> 不拒答
      * coverage 低   -> 库外专名（量子纠缠焊接机）-> 拒答
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

s=RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
con=s._connect(); frag,params=scope_conditions(s.material_scope,"d")
cache={}
def phrase_df(text):
    if text in cache: return cache[text]
    p=RET.term_to_phrase(text)
    if not p: cache[text]=-1; return -1
    sql=("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
         "join contexts c on c.doc_id=d.doc_id and c.unit_index=f.unit_index "
         "where assets_fts match ? and d.sensitive_status='SAFE' and d.extract_status='indexed' "
         "and d.source_root in ("+",".join("?" for _ in AUTHORIZED_ROOTS)+") "+frag)
    try: v=con.execute(sql,(p,*AUTHORIZED_ROOTS,*params)).fetchone()[0]
    except Exception: v=-1
    cache[text]=v; return v

def best_coverage(text):
    """贪心：优先用最长真实子短语覆盖（允许跨 CJK/ASCII 段，用索引）。"""
    n=len(text); covered=[False]*n
    L=min(n-1, 8)
    while L>=2:
        i=0
        while i+L<=n:
            if not any(covered[i:i+L]) and phrase_df(text[i:i+L])>0:
                for k in range(i,i+L): covered[k]=True
            i+=1
        L-=1
    return sum(covered)/n if n else 0.0

STOP = set("的是了在和与或及之其这那个什么怎为啥哪多少如何可以能否请帮我给把被让从对么呢吧啊")
def subject_phrase(q):
    out=[]
    for ch in str(q):
        if ch in STOP: break
        out.append(ch)
    return "".join(out).strip()

CASES=[("NEG","量子纠缠焊接机的脉冲频率是多少"),("NEG","贝尔不等式实验在本课程哪一页讲的"),
       ("NEG","股票K线图怎么分析"),("NEG","区块链技术的应用"),("NEG","核磁共振的原理"),
       ("NEG","5G基站的建设成本"),("NEG","超导磁悬浮车间的安全距离是多少"),
       ("NEG","反重力推进器的功率是多少"),("NEG","量子计算机的退相干时间是多少"),
       ("NEG","液氮杜瓦瓶的真空度低于多少要返厂检漏"),
       ("POS","示教器是什么"),("POS","二极管为啥只能一个方向通电"),
       ("POS","9V 电源点亮 LED 压降按多少算"),("POS","报警码 10036 是什么意思"),
       ("POS","整流滤波稳压电路的作用"),("POS","工件坐标系如何标定"),
       ("POS","轨迹规划 碰撞检测"),("POS","急停按钮的作用"),
       ("POS","PLC 与机器人的通讯方式"),
       ("POS2","节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？"),
       ("POS2","仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？"),
       ("POS2","吸盘模块的信号连接一共接了几条线？"),
       ("POS2","数控车床的对刀步骤和刀补怎么设置？")]
for tag,q in CASES:
    sp=subject_phrase(q)
    w=phrase_df(sp) if sp else -1
    cov=best_coverage(sp) if sp and w==0 else None
    print("%-5s whole=%-5s cov=%-5s len=%-2d %-18s | %s" % (
        tag,w,("%.2f"%cov) if cov is not None else "-",len(sp),sp,q[:30]))
con.close()
