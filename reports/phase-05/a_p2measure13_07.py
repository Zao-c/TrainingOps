
# -*- coding: utf-8 -*-
"""P2 判据原型 v13：主语短语的「可拼装性」。

对主语名词短语做贪心最长匹配（用短语级 DF 作词典）：
  * 若整段都能被 <=N 字的已知短语拼出来 -> 它是由真实词组成的短语（如
    「整流滤波稳压电路」= 整流+滤波+稳压+电路）-> 语料里有对应概念
  * 若存在较长的「无法拼装」残片 -> 库外专名
"""
from __future__ import annotations
import os, re, sys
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

STOP = set("的是了在和与或及之其这那个什么怎为啥哪多少如何可以能否请帮我给把被让从对么呢吧啊")
def subject_phrase(q):
    out=[]
    for ch in str(q):
        if ch in STOP: break
        out.append(ch)
    return "".join(out).strip()

def assemble(text, maxlen=6):
    """贪心最长匹配；返回 (未覆盖最长残片长度, 词表)。"""
    i=0; n=len(text); unc=[False]*n; words=[]
    while i<n:
        best=0
        for L in range(min(maxlen,n-i),1,-1):
            if phrase_df(text[i:i+L])>0:
                best=L; break
        if best: words.append(text[i:i+best]); i+=best
        else: unc[i]=True; i+=1
    mx=0;cur=0
    for u in unc:
        cur=cur+1 if u else 0; mx=max(mx,cur)
    return mx, sum(unc), words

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
       ("POS2","那个把两路检索结果排名合并起来的融合方法，打分公式是啥？"),
       ("POS2","吸盘模块的信号连接一共接了几条线？"),
       ("POS2","数控车床的对刀步骤和刀补怎么设置？"),
       ("POS2","这台机器人重复定位精度是正负多少毫米、最大负载多少公斤？")]
for tag,q in CASES:
    sp=subject_phrase(q)
    mx,tot,words=assemble(sp)
    print("%-5s max_unc=%-2d tot=%-2d words=%-34s | %s" % (tag,mx,tot,str(words)[:32],q[:30]))
con.close()
