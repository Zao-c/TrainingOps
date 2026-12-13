
# -*- coding: utf-8 -*-
"""ABSTAIN-07 收敛实验：一次性评估规则变体，覆盖全部验收集。

集合：
  NEG_P2     必须拒答（10 条库外专名/型号）
  MULTI      多问句型，必须不拒答（5 条）
  NORMAL     正常问句，必须不拒答（10 条）
  POS_PH2    口语改写正例，必须不拒答（9 条）
变体：
  V1 现状（run_start/after_limit/ascii_mix 任一）
  V2 仅限「首个 CJK run」
  V3 仅限「首个 CJK run 的起点」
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

RARE=50
LIMIT=set("的是台款种个条把对于和与在")

def make_probe(s):
    con=s._connect(); frag,params=scope_conditions(s.material_scope,"d"); cache={}
    def df(t):
        t=str(t)
        if t in cache: return cache[t]
        p=RET.term_to_phrase(t) if len(t)>2 else '"%s"'%t.replace('"','""')
        sql=("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
             "join contexts c on c.doc_id=d.doc_id and c.unit_index=f.unit_index "
             "where assets_fts match ? and d.sensitive_status='SAFE' and d.extract_status='indexed' "
             "and d.source_root in ("+",".join("?" for _ in AUTHORIZED_ROOTS)+") "+frag)
        try: v=con.execute(sql,(p,*AUTHORIZED_ROOTS,*params)).fetchone()[0]
        except Exception: v=-1
        cache[t]=v; return v
    return df, con

def spans(q, df, mode):
    raw=str(q); n=len(raw)
    # 首个 CJK run 的区间
    m=RET.CJK.search(raw)
    first=(m.start(),m.end()) if m else (0,0)
    rare=[False]*n
    for i in range(n-1):
        bg=raw[i:i+2]
        cl=RET.CJK.fullmatch(bg[0]) is not None; cr=RET.CJK.fullmatch(bg[1]) is not None
        if cl and cr:
            if RET.quality_score(bg)<=0: continue
            d=df(bg)
            if d is not None and 0<=d<=RARE: rare[i]=True; rare[i+1]=True
        elif (cl and bg[1].isalnum()) or (cr and bg[0].isalnum()):
            rare[i]=True; rare[i+1]=True
    out=[]; i=0
    while i<n:
        if not rare[i]: i+=1; continue
        j=i
        while j<n and rare[j]: j+=1
        seg=raw[i:j]
        # 整句是否含真实硬实体
        ent_ok=False
        for e in RET.extract_hard_entities(raw):
            if df(e)>0: ent_ok=True; break
        if not ent_ok and len(seg)>=3:
            run_start=(i==0) or (not RET.CJK.fullmatch(raw[i-1]))
            prev=raw[i-1] if i>0 else ""
            after_limit=prev in LIMIT
            has_mix=any((RET.CJK.fullmatch(seg[k]) is None)!=(RET.CJK.fullmatch(seg[k+1]) is None) for k in range(len(seg)-1))
            in_first = first[0]<=i<first[1]
            if mode=="V1":
                ok = run_start or after_limit or has_mix
            elif mode=="V2":
                ok = in_first and (run_start or after_limit or has_mix)
            else:  # V3
                ok = in_first and (i==first[0] or after_limit or has_mix)
            if ok:
                # 整串短语是否存在
                whole=df(seg)
                if whole==0: out.append(seg)
        i=j
    return out

NEG=["液氮杜瓦瓶的真空度低于多少要返厂检漏","报警码 7A3F 对应的伺服驱动器故障怎么复位",
     "KR 9999 TITAN 机械臂的负载参数是多少","HX-8800 型焊接机器人的焊接电流标定参数是多少",
     "超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少","量子计算机的退相干时间是多少",
     "量子纠缠焊接机的脉冲频率是多少","区块链技术的应用","贝尔不等式实验在本课程哪一页讲的"]
MULTI=["实验课上分几组、各担任什么角色？测电压和测电流时表笔应该怎么接？",
       "产线上直接拿真机调程序，会付出哪几类代价？",
       "把队首件移出队列，和暂停队列线性运动，对集合里其余工件分别有什么影响？",
       "四种基本运动指令分别走什么路径、各适合什么用途？",
       "只判断一次、多分支、条件重复、次数已知、按值分多路，分别该选哪条逻辑指令？"]
NORMAL=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
        "报警码 10036 是什么意思","机器人报警 10036 怎么处理","整流滤波稳压电路的作用",
        "工件坐标系如何标定","轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
POS2=["节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？",
      "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？",
      "那个把两路检索结果排名合并起来的融合方法，打分公式是啥？",
      "向量检索和关键词检索各自擅长什么，为什么要把它们凑一块儿用？",
      "码垛工作站的教案任务标题里，动态夹具和 Pick&Place 是哪个任务？",
      "继电器接了控制信号却死活不动，电源12V、控制端还测到5V，先查哪儿？",
      "吸盘模块的信号连接一共接了几条线？","数控车床的对刀步骤和刀补怎么设置？",
      "这台机器人重复定位精度是正负多少毫米、最大负载多少公斤？"]

s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
df,con=make_probe(s)
for mode in ("V1","V2","V3"):
    neg_hit=sum(1 for q in NEG if spans(q,df,mode))
    multi_bad=[q[:24] for q in MULTI if spans(q,df,mode)]
    norm_bad=[q[:24] for q in NORMAL if spans(q,df,mode)]
    pos_bad=[q[:24] for q in POS2 if spans(q,df,mode)]
    print("%s  NEG命中=%d/%d  MULTI误拒=%d  NORMAL误拒=%d  POS2误拒=%d" % (
        mode,neg_hit,len(NEG),len(multi_bad),len(norm_bad),len(pos_bad)))
    if multi_bad: print("     MULTI:",multi_bad)
    if norm_bad: print("     NORMAL:",norm_bad)
    if pos_bad: print("     POS2:",pos_bad)
con.close()
