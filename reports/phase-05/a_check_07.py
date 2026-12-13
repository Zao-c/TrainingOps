
# -*- coding: utf-8 -*-
import json, os, sys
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

NEG=["液氮杜瓦瓶的真空度低于多少要返厂检漏",
     "这台设备 PLC 型号 S7-1500 固件升级步骤",
     "HX-8800 型焊接机器人的焊接电流标定参数是多少",
     "ISO 13849 PLd 认证要走哪些流程",
     "报警码 7A3F 对应的伺服驱动器故障怎么复位",
     "KR 9999 TITAN 机械臂的负载参数是多少"]
POS=["报警码 10036 是什么意思",
     "9V 电源点亮 LED 压降按多少算",
     "二极管为啥只能一个方向通电",
     "示教器是什么"]
for mode in ("baseline","multipath"):
    print("="*70); print("MODE:", mode)
    for tag,qs in (("NEG",NEG),("POS",POS)):
        for q in qs:
            r=svc(mode).search(q,"TV-SYN-001",3)
            ab=r.get("rag_multipath_abstain") or {}
            print("%s %-3s n=%d resolved=%-5s reason=%-26s code=%s" % (
                tag, "", len(r["citations"]), r["resolved"], r["reason"], ab.get("code")))
            print("     Q:", q)
