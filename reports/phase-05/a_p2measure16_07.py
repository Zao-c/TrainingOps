
# -*- coding: utf-8 -*-
"""P2 判据原型 v16：候选证据对「主语短语」的覆盖率。

主语短语（截到首个功能字/疑问词）是查询的核心限定。
若候选正文对该短语的 bigram 覆盖率很低 -> 证据只支撑主题、不支撑限定 -> 拒答。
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

STOP = set("的是了在和与或及之其这那个什么怎为啥哪多少如何可以能否请帮我给把被让从对么呢吧啊")
def subject_phrase(q):
    out=[]
    for ch in str(q):
        if ch in STOP: break
        out.append(ch)
    return "".join(out).strip()

def coverage(phrase, cand):
    bigs=[]
    for b in RET._bigrams(phrase):
        if RET.CJK.fullmatch(b) and b not in bigs: bigs.append(b)
    if not bigs: return None, []
    hit=[b for b in bigs if b in cand]
    return len(hit)/len(bigs), bigs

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
       ("POS2","数控车床的对刀步骤和刀补怎么设置？"),
       ("POS2","那个把两路检索结果排名合并起来的融合方法，打分公式是啥？")]
for tag,q in CASES:
    sp=subject_phrase(q); cand=cand_text(q)
    cov,bigs=coverage(sp,cand)
    print("%-5s cov=%-6s %-18s bigs=%-40s | %s" % (
        tag,("%.2f"%cov) if cov is not None else "-",sp,str(bigs)[:38],q[:28]))
con.close()
