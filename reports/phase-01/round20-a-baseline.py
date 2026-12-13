
# -*- coding: utf-8 -*-
"""复现 Lead 的基线缺陷：整句被拒但子问题1 有证据。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService

def svc():
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode="multipath")

CASES=[
 ("整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？",
  "整流滤波稳压电路的作用是什么","反重力推进器的功率是多少"),
 ("工件坐标系如何标定？报警码 7A3F 对应的伺服驱动器故障怎么复位？",
  "工件坐标系如何标定","报警码 7A3F 对应的伺服驱动器故障怎么复位"),
 ("急停按钮的作用是什么？液氮杜瓦瓶的真空度低于多少要返厂检漏？",
  "急停按钮的作用是什么","液氮杜瓦瓶的真空度低于多少要返厂检漏"),
]
for whole,q1,q2 in CASES:
    rw=svc().search(whole,"TV-SYN-001",3)
    r1=svc().search(q1,"TV-SYN-001",3)
    r2=svc().search(q2,"TV-SYN-001",3)
    print("整句 n=%d %s" % (len(rw["citations"]), rw["reason"]))
    print("  子1 n=%d %s" % (len(r1["citations"]), r1["reason"]))
    print("  子2 n=%d %s" % (len(r2["citations"]), r2["reason"]))
    print("  |", whole)
