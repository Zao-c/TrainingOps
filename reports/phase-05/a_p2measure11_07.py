
# -*- coding: utf-8 -*-
"""P2 判据原型 v11：以候选为基准的「限定词覆盖」。

对查询的每个内容 bigram，计算它在**授权语料**中的 DF（信息量），
分成：
  * 通用词：DF 大（>= COMMON_T），候选命中属正常
  * 限定词：DF 小（< COMMON_T），是具体限定，必须被候选覆盖
判据：限定词覆盖率过低 -> 证据只支撑主题、不支撑具体限定 -> 拒答。
"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql

s=RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")

def cand_text(q):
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

P2=["超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少","量子纠缠焊接机的脉冲频率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏","股票K线图怎么分析","核磁共振的原理",
    "5G基站的建设成本","区块链技术的应用","贝尔不等式实验在本课程哪一页讲的"]
POS=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
     "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
     "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
POS2=["节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？",
      "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？",
      "那个把两路检索结果排名合并起来的融合方法，打分公式是啥？",
      "向量检索和关键词检索各自擅长什么，为什么要把它们凑一块儿用？",
      "码垛工作站的教案任务标题里，动态夹具和 Pick&Place 是哪个任务？",
      "继电器接了控制信号却死活不动，电源12V、控制端还测到5V，先查哪儿？",
      "吸盘模块的信号连接一共接了几条线？","数控车床的对刀步骤和刀补怎么设置？"]
con=s._connect(); probe=s._evidence_df_probe(con)
for tag,qs in (("P2负例",P2),("Lead反向对照",POS),("口语正例",POS2)):
    print("="*80); print(tag)
    for q in qs:
        cand=cand_text(q)
        bigs=[]
        for b in RET._bigrams(q):
            if RET.CJK.fullmatch(b) and RET.quality_score(b)>0 and b not in bigs: bigs.append(b)
        info=[(b,probe(b),b in cand) for b in bigs]
        # 限定词 = DF 小；分别看阈值
        for T in (30,60,120):
            spec=[(b,d,c) for b,d,c in info if d<=T]
            if not spec: 
                print("  T=%-4d n=0 ratio=1.00 | %s" % (T,q[:34])); continue
            cov=sum(1 for b,d,c in spec if c)
            print("  T=%-4d spec=%2d cov=%2d ratio=%.2f | %s" % (T,len(spec),cov,cov/len(spec),q[:34]))
        print("     ", info)
con.close()
