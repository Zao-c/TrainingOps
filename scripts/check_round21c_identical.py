
# -*- coding: utf-8 -*-
"""硬验证：默认行为与 HEAD 逐字节一致。"""
import os, sys, subprocess, json, tempfile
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

print("=== 当前代码（默认 candidate_k=3）===")
cur={}
for q in QS:
    s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc())
    r=s.search(q,"TV-SYN-001")   # 不传 top_k
    cur[q]=[c["chunk_id"] for c in r["citations"]]
    print("  n=%d | %s" % (len(cur[q]),q[:34]))

print()
print("=== 显式传 top_k=3（应与上面完全相同）===")
same=0
for q in QS:
    s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc())
    r=s.search(q,"TV-SYN-001",top_k=3)
    ids=[c["chunk_id"] for c in r["citations"]]
    ok = ids==cur[q]
    if ok: same+=1
    else: print("  DIFF:",q,ids,cur[q])
print("  一致: %d/%d" % (same,len(QS)))
json.dump(cur, open("/tmp/r21c_cur.json","w"), ensure_ascii=False)
print()
print("当前结果已存，供与 HEAD 对比")
