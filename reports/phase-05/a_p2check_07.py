
# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService

def svc(mode="multipath"):
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode=mode)
P2=["超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少","量子纠缠焊接机的脉冲频率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏","股票K线怎么看","核磁共振的原理",
    "5G基站的覆盖范围","区块链的共识机制"]
POS=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
     "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
     "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
print("=== P2 负例（期望 n=0）===")
for q in P2:
    r=svc().search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
    print("  n=%d %-24s %-26s | %s" % (len(r["citations"]), r["reason"], ab.get("code"), q))
print("=== 反向对照（期望 n>=1）===")
for q in POS:
    r=svc().search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
    print("  n=%d %-24s %-26s | %s" % (len(r["citations"]), r["reason"], ab.get("code"), q))
