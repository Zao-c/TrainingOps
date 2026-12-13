
# -*- coding: utf-8 -*-
"""Round 20 端到端对照：真实服务 + 真实节点逻辑。"""
import os, sys, json
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.agent.multi_question import split_questions

def svc():
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode="multipath")

def run(q):
    s=svc(); subs=split_questions(q)
    rows=[]
    for sub in subs:
        r=s.search(sub,"TV-SYN-001",3)
        rows.append((sub, len(r["citations"]), r["reason"],
                     [c["chunk_id"] for c in r["citations"]]))
    return subs, rows

GROUPS=[
 ("A 全有答案", "整流滤波稳压电路的作用是什么？工件坐标系如何标定？"),
 ("B 部分有答案(核心)", "整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？"),
 ("C 部分有答案(核心)", "工件坐标系如何标定？报警码 7A3F 对应的伺服驱动器故障怎么复位？"),
 ("D 部分有答案(核心)", "急停按钮的作用是什么？液氮杜瓦瓶的真空度低于多少要返厂检漏？"),
 ("E 全无答案", "反重力推进器的功率是多少？液氮杜瓦瓶的真空度低于多少要返厂检漏？"),
 ("F 单问题(零回归)", "示教器是什么"),
 ("G 不可拆完整问题", "9V 电源点亮 LED 压降按多少算"),
 ("H 枚举型不拆", "四种基本运动指令分别走什么路径、各适合什么用途？"),
 ("I 任务书示例", "实验课分几组？每组负责什么？测电压和测电流时万用表应该怎么接？"),
]
for tag,q in GROUPS:
    subs,rows=run(q)
    print("="*78); print("%s | %s" % (tag,q)); print("  拆成 %d 段" % len(subs))
    for sub,n,reason,ids in rows:
        print("    n=%d %-24s | %s" % (n,reason,sub[:44]))
        for cid in ids: print("         ",cid)
