
# -*- coding: utf-8 -*-
"""P2 测量 v2：查询最长连续片段在候选正文中的覆盖长度。

对查询的每个 CJK 连续段（run），计算「该 run 中最长的、在候选正文里
以连续子串形式出现的长度」。这是「具体限定被证据支撑」的直接度量。
"""
from __future__ import annotations
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql

def cand_text(s,q):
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

def longest_covered(run, cand):
    best=""
    n=len(run)
    for i in range(n):
        for j in range(n,i+1,-1):
            if j-i<=len(best): break
            if run[i:j] in cand:
                best=run[i:j]; break
    return best

def runs_of(q):
    return [r for r in RET.CJK.findall(str(q)) if len(r)>=2]

P2=["超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少","量子纠缠焊接机的脉冲频率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏"]
POS=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
     "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
     "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
POS2=["节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？",
      "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？",
      "前面说的那个『混合检索』我没跟上，它比单独一种检索强在哪儿？",
      "那个让静态模型动起来的组件，把工具拖进去以后要设成什么角色才继承工具属性？",
      "吸盘模块的信号连接一共接了几条线？",
      "这台机器人重复定位精度是正负多少毫米、最大负载多少公斤？",
      "数控车床的对刀步骤和刀补怎么设置？"]
s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
for tag,qs in (("P2负例",P2),("Lead反向对照",POS),("口语正例",POS2)):
    print("="*80); print(tag)
    for q in qs:
        cand=cand_text(s,q)
        print("  Q:",q)
        for run in runs_of(q):
            lc=longest_covered(run,cand)
            print("     run=%-22s len=%2d  最长连续覆盖=%-8s(%d)  ratio=%.2f" % (
                run,len(run),lc,len(lc),len(lc)/len(run)))
