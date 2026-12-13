
# -*- coding: utf-8 -*-
"""P1/P2 修复验收：真实 stdout 证据汇总。

A) 9 条正常问句：baseline + multipath 都 HIT（零误拒）
B) 无答案全集：全部拒答（两档 reason）
C) 清空 NO_ANSWER_MARKERS 后的拒答能力（词表依赖度）
"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

def svc(mode="baseline"):
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode=mode)

NORMAL=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
        "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
        "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式",
        "机器人报警 10036 怎么处理"]
NOANS=["液氮杜瓦瓶的真空度低于多少要返厂检漏","报警码 7A3F 对应的伺服驱动器故障怎么复位",
       "KR 9999 TITAN 机械臂的负载参数是多少","HX-8800 型焊接机器人的焊接电流标定参数是多少",
       "超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少","量子计算机的退相干时间是多少"]

print("="*80); print("A) 正常问句（期望 baseline/multipath 都 n>=1）"); print("="*80)
bad=0
for q in NORMAL:
    row=[]
    for mode in ("baseline","multipath"):
        r=svc(mode).search(q,"TV-SYN-001",3)
        row.append("%s:n=%d" % (mode[0].upper(), len(r["citations"])))
        if len(r["citations"])==0: bad+=1
    print("  %-42s %s" % (q, "  ".join(row)))
print("  误拒总数:", bad)

print("="*80); print("B) 无答案（期望全部 n=0，reason 两档）"); print("="*80)
leak=0
for q in NOANS:
    for mode in ("baseline","multipath"):
        r=svc(mode).search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
        if len(r["citations"])>0: leak+=1
        print("  %-9s n=%d %-24s %-26s | %s" % (mode,len(r["citations"]),r["reason"],ab.get("code"),q))
print("  泄漏总数:", leak)

print("="*80); print("C) 清空 NO_ANSWER_MARKERS（词表依赖度，如实记录）"); print("="*80)
MARKER_QS=["量子纠缠焊接机的脉冲频率是多少","贝尔不等式实验在本课程哪一页讲的",
           "股票K线图怎么分析","核磁共振的原理","5G基站的建设成本","区块链技术的应用"]
print("  A 组（保留词表 %d 条）:" % len(RET.NO_ANSWER_MARKERS))
for q in MARKER_QS:
    r=svc("multipath").search(q,"TV-SYN-001",3)
    print("    n=%d %-26s | %s" % (len(r["citations"]), r["reason"], q))
RET.NO_ANSWER_MARKERS = ()
print("  B 组（词表清空）:")
for q in MARKER_QS:
    r=svc("multipath").search(q,"TV-SYN-001",3)
    print("    n=%d %-26s | %s" % (len(r["citations"]), r["reason"], q))
