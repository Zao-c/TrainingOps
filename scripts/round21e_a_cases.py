# -*- coding: utf-8 -*-
"""Round 21-E Agent A：Lead 的 5 个用例实测（grounded 模式）。"""
import json, os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService
from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
from src.rag import answer as A

REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
grants = runner.read_grants(REAL_DB)

def ctx_for(classes):
    return TrustedContext.from_session(
        "probe", Role.STUDENT, "T-SYN", classes, "probe-trace", "probe-request")

def tv_for(classes):
    allowed = sorted(CourseRAGService(build_syn_index(), ctx_for(classes))
                     .derive_allowed_task_versions())
    return allowed[0]

CASES = [
    ("时序电路分析要写出哪几种方程", ["C1-SYN"]),
    ("雷雨天巡视高压设备要穿什么", ["C1-SYN"]),
    ("EtherCAT 从站数量上限是多少", ["C1-SYN"]),
    ("LM317 最大输出电流是多少", ["C1-SYN"]),
    ("工业机器人坐标系设置操作步骤", ["C2-SYN"]),
]

for q, classes in CASES:
    tv = tv_for(classes)
    scope = runner.build_scope(grants, classes)
    svc = RealLibraryRAGService(ctx_for(classes), db_path=REAL_DB,
                                material_scope=scope, query_mode="baseline",
                                candidate_k=10, answer_citation_k=5)
    res = svc.search(q, tv)
    cites = res.get("citations") or []
    out = A.generate_grounded_answer(q, cites)
    print("=" * 74)
    print("Q:", q)
    print("  n_citations =", len(cites), "| level =", out["level"])
    print("  enum_items =", out["enum_items"])
    print("  gap =", out["gap"])
    print("  dropped =", out["dropped"][:3])
    print("  answer =", repr(out["answer"])[:600])
