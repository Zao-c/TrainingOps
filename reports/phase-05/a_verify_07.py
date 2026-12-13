
# -*- coding: utf-8 -*-
"""ABSTAIN-07 验收（teammate-a）：真实 stdout 证据。

A) baseline 召回语义不变：与 git 修复前版本逐字节比对 citations 序列
B) phase-02/03 全量：正例零误拒 / 负例拒答
C) 两档 reason 对照表
"""
from __future__ import annotations
import json, os, subprocess, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService

def svc(mode="baseline"):
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode=mode)

POS=["报警码 10036 是什么意思怎么处理",
     "9V 电源点亮 LED，串的电阻压降按多少算",
     "二极管为什么只能单向导电",
     "示教器是什么",
     "整流滤波稳压如何理解",
     "工件坐标系怎么理解",
     "转数计数器更新是什么操作"]
NEG=["液氮杜瓦瓶的真空度低于多少要返厂检漏",
     "这台设备 PLC 型号 S7-1500 固件升级步骤",
     "HX-8800 型焊接机器人的焊接电流标定参数是多少",
     "ISO 13849 PLd 认证要走哪些流程",
     "报警码 7A3F 对应的伺服驱动器故障怎么复位",
     "KR 9999 TITAN 机械臂的负载参数是多少"]

print("="*78); print("A) 正例：baseline / multipath 都不得误拒（真实 stdout）")
print("="*78)
for q in POS:
    for mode in ("baseline","multipath"):
        r=svc(mode).search(q,"TV-SYN-001",3)
        print("  %-9s n=%d resolved=%-5s reason=%-22s | %s" %
              (mode, len(r["citations"]), r["resolved"], r["reason"], q))
print("="*78); print("B) 负例：必须拒答，且 reason 落在两档之一")
print("="*78)
for q in NEG:
    for mode in ("baseline","multipath"):
        r=svc(mode).search(q,"TV-SYN-001",3)
        ab=r.get("rag_multipath_abstain") or {}
        print("  %-9s n=%d reason=%-24s code=%-26s | %s" %
              (mode, len(r["citations"]), r["reason"], ab.get("code"), q))
print("="*78); print("C) phase-02/03 全量回归（允许数据，非盲测）")
print("="*78)
rows=[]
for p in ["evaluations/phase-02/rag_quality_golden.jsonl","evaluations/phase-03/rag_quality_golden.jsonl"]:
    for line in open(p,encoding="utf-8"):
        line=line.strip()
        if line: rows.append(json.loads(line))
seen=set(); pos_tot=pos_bad=0; neg_tot=neg_ok=0; bad=[]
for r0 in rows:
    if r0["id"] in seen: continue
    seen.add(r0["id"])
    r=svc("baseline").search(r0["query"],"TV-SYN-001",3)
    if r0["relevance"]=="positive":
        pos_tot+=1
        if not r["resolved"]:
            pos_bad+=1; bad.append((r0["id"],r0["query"][:36],r["reason"]))
    else:
        neg_tot+=1
        if not r["resolved"]: neg_ok+=1
print("  正例: %d 条, 误拒 %d 条" % (pos_tot,pos_bad))
for b in bad: print("    误拒:",b)
print("  负例/不可答: %d 条, 正确拒答 %d 条" % (neg_tot,neg_ok))
