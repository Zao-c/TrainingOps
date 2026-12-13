
# -*- coding: utf-8 -*-
"""用真实代码验证全部集合（收敛判据）。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

def svc(mode="multipath"):
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode=mode)

NEG=["液氮杜瓦瓶的真空度低于多少要返厂检漏","报警码 7A3F 对应的伺服驱动器故障怎么复位",
     "KR 9999 TITAN 机械臂的负载参数是多少","HX-8800 型焊接机器人的焊接电流标定参数是多少",
     "超导磁悬浮车间的安全距离是多少","反重力推进器的功率是多少","量子计算机的退相干时间是多少",
     "量子纠缠焊接机的脉冲频率是多少","区块链技术的应用","贝尔不等式实验在本课程哪一页讲的",
     "股票K线图怎么分析","核磁共振的原理","5G基站的建设成本"]
MULTI=["实验课上分几组、各担任什么角色？测电压和测电流时表笔应该怎么接？",
       "产线上直接拿真机调程序，会付出哪几类代价？",
       "把队首件移出队列，和暂停队列线性运动，对集合里其余工件分别有什么影响？",
       "四种基本运动指令分别走什么路径、各适合什么用途？",
       "只判断一次、多分支、条件重复、次数已知、按值分多路，分别该选哪条逻辑指令？",
       "程序调不通时，应该按什么顺序排查？原则是什么？",
       "第 12 周到第 17 周分别安排什么内容，总课时多少？"]
NORMAL=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
        "报警码 10036 是什么意思","机器人报警 10036 怎么处理","整流滤波稳压电路的作用",
        "工件坐标系如何标定","轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
POS2=["节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？",
      "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？",
      "那个把两路检索结果排名合并起来的融合方法，打分公式是啥？",
      "向量检索和关键词检索各自擅长什么，为什么要把它们凑一块儿用？",
      "码垛工作站的教案任务标题里，动态夹具和 Pick&Place 是哪个任务？",
      "继电器接了控制信号却死活不动，电源12V、控制端还测到5V，先查哪儿？",
      "吸盘模块的信号连接一共接了几条线？","数控车床的对刀步骤和刀补怎么设置？",
      "这台机器人重复定位精度是正负多少毫米、最大负载多少公斤？"]
for tag,qs,expect in (("NEG(期望拒答)",NEG,0),("MULTI(期望不拒)",MULTI,1),
                      ("NORMAL(期望不拒)",NORMAL,1),("POS2(期望不拒)",POS2,1)):
    print("="*72); print(tag)
    bad=0
    for q in qs:
        r=svc("multipath").search(q,"TV-SYN-001",3)
        n=len(r["citations"]); ab=r.get("rag_multipath_abstain") or {}
        ok = (n==0) if expect==0 else (n>0)
        if not ok: bad+=1
        print("  %s n=%d %-26s %-24s | %s" % ("OK " if ok else "BAD",n,r["reason"],ab.get("code"),q[:40]))
    print("  不合预期:",bad,"/",len(qs))
