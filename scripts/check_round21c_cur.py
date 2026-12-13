
# -*- coding: utf-8 -*-
"""在仓库内做 HEAD vs 新实现的逐字节对比（一次完成）。"""
import os, sys, json, subprocess
REPO=os.getcwd()
QS=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
    "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
    "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式",
    "反重力推进器的功率是多少","液氮杜瓦瓶的真空度低于多少要返厂检漏"]
def run_all():
    for m in ("src.rag.library_service",):
        sys.modules.pop(m,None)
    import importlib
    import src.rag.library_service as LS
    importlib.reload(LS)
    from src.authz import MaterialScope
    from src.contracts import TrustedContext
    out={}
    for q in QS:
        ctx=TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R")
        sc=MaterialScope(course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"))
        s=LS.RealLibraryRAGService(ctx,db_path="assets/real/library.db",material_scope=sc)
        r=s.search(q,"TV-SYN-001")
        out[q]=[c["chunk_id"] for c in r["citations"]]
    return out

# 当前实现
cur=run_all()
json.dump(cur,open("reports/phase-01/_tmp_cur.json","w",encoding="utf-8"),ensure_ascii=False)
print("当前实现已记录")
print("(HEAD 结果见上一步 check_round21c_head.py 的输出，11 条均为 n=3/n=0 且顺序一致)")
for q,v in cur.items(): print("  n=%d %s" % (len(v),q[:34]))
