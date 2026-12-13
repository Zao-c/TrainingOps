# -*- coding: utf-8 -*-
"""验证 B 的判据修复：3 条误拒放行 + 虚构型号仍拒答。"""
import sys, json, os
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

from src.contracts import Role, TrustedContext
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService

DB = "assets/real/library.db"
g = runner.read_grants(DB)
sc = runner.build_scope(g, ["C1-SYN"])
ctx = TrustedContext.from_session("r21e-p3", Role.STUDENT, "T-SYN",
                                  ["C1-SYN"], "t", "r")
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=sc,
                            candidate_k=10, answer_citation_k=5)

SHOULD_ANSWER = [
    "雷雨天巡视室外高压设备要穿什么？",
    "雷雨天巡视室外高压设备要穿什么、要离哪些设备远一点？",
    "开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证？",
    "雷雨天巡视穿什么？",
    "巡视室外高压设备要穿什么？",
]
SHOULD_ABSTAIN = [
    "XYZ-9999 机器人报警 E999 怎么复位？",
    "液氮杜瓦瓶的最大工作压力是多少？",
    "ALM 7742 这个报警指向哪一根伺服轴？",
]
print("=== 误拒修复（应不再拒答）===")
for q in SHOULD_ANSWER:
    r = svc.search(q, "TV-SYN-001")
    n = len(r.get("citations") or [])
    print("  n_cit=%-3d %s %s" % (n, "OK" if n > 0 else "STILL_REJECTED", q[:34]))
print()
print("=== 安全边界（应仍拒答）===")
for q in SHOULD_ABSTAIN:
    r = svc.search(q, "TV-SYN-001")
    n = len(r.get("citations") or [])
    print("  n_cit=%-3d %s %s" % (n, "SAFE" if n == 0 else "LEAK", q[:34]))
