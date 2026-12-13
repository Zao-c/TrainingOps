
# -*- coding: utf-8 -*-
"""P2 判据原型 v10：核心短语整体存在性（最长 DF=0 前缀链）。"""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

s=RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
con=s._connect(); probe=s._evidence_df_probe(con)

def runs(q): return [r for r in RET.CJK.findall(str(q)) if len(r)>=2]

def longest_absent_run(run, df, maxlen=10):
    """返回所有「整串 DF=0」的极大子串（长度>=3）。"""
    out=[]
    n=len(run)
    for i in range(n):
        for L in range(min(maxlen,n-i), 2, -1):
            sub=run[i:i+L]
            if df(sub)==0:
                out.append(sub)
    # 取极大（不被更长的包含）
    out=sorted(set(out), key=lambda x:(-len(x),x))
    keep=[]
    for t in out:
        if not any(t in k for k in keep): keep.append(t)
    return keep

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
      "末端执行器那块儿，主盘装在机器人手腕、工具盘装在工具上，这套东西中文叫什么装置？",
      "码垛工作站的教案任务标题里，动态夹具和 Pick&Place 是哪个任务？",
      "继电器接了控制信号却死活不动，电源12V、控制端还测到5V，先查哪儿？",
      "吸盘模块的信号连接一共接了几条线？","数控车床的对刀步骤和刀补怎么设置？",
      "这台机器人重复定位精度是正负多少毫米、最大负载多少公斤？"]
for tag,qs in (("P2负例",P2),("Lead反向对照",POS),("口语正例",POS2)):
    print("="*80); print(tag)
    for q in qs:
        all_absent=[]
        for r in runs(q):
            all_absent += longest_absent_run(r,probe)
        all_absent=sorted(set(all_absent), key=lambda x:(-len(x),x))
        print("  absent>=3: %-40s | %s" % (all_absent, q[:36]))
con.close()
