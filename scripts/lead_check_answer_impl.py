# -*- coding: utf-8 -*-
"""直接验证 answer.py 的实际输出（7 类重点对照）。"""
import json, sys
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

from src.contracts import Role, TrustedContext
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService
from src.rag import answer as A

DB = "assets/real/library.db"
grants = runner.read_grants(DB)
sc = runner.build_scope(grants, ["C1-SYN"])
ctx = TrustedContext.from_session("r21e-check", Role.STUDENT, "T-SYN",
                                  ["C1-SYN"], "t", "r")
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=sc,
                            query_mode="baseline", candidate_k=10,
                            answer_citation_k=5)

CASES = [
    ("时序电路分析时一般要先写出哪几种方程？", "应含 时钟/输出/驱动方程"),
    ("雷雨天巡视室外高压设备要穿什么？", "应含 绝缘靴/避雷器"),
    ("EtherCAT 从站数量上限是多少？", "应说明缺口，不编造"),
    ("LM317 最大输出电流是多少？", "应说明缺口，不编造"),
    ("工业机器人的坐标系怎么设置？", "应含操作步骤"),
]
for q, expect in CASES:
    res = svc.search(q, "TV-SYN-001")
    cits = res.get("citations") or []
    r = A.generate_grounded_answer(q, cits)
    print("=" * 70)
    print("Q:", q)
    print("  期望:", expect)
    print("  level:", r.get("level"))
    print("  n_citations:", len(cits))
    print("  answer:", str(r.get("answer"))[:300])
    if r.get("enum_items"):
        print("  enum:", r["enum_items"][:6])
    if r.get("gap"):
        print("  gap:", r["gap"])
    print("  claims:", len(r.get("claims") or []))
