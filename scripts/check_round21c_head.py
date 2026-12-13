
# -*- coding: utf-8 -*-
"""HEAD 基线结果（用于逐字节对比）。"""
import os, sys, json
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
QS=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
    "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
    "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式",
    "反重力推进器的功率是多少","液氮杜瓦瓶的真空度低于多少要返厂检漏"]
def ctx():
    return TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R")
def sc():
    return MaterialScope(course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"))
out={}
for q in QS:
    s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc())
    r=s.search(q,"TV-SYN-001")
    out[q]=[c["chunk_id"] for c in r["citations"]]
json.dump(out, open("/tmp/r21c_head.json","w"), ensure_ascii=False)
print("HEAD 基线已存")
for q,v in out.items(): print("  n=%d %s" % (len(v),q[:34]))
