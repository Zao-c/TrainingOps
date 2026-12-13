
# -*- coding: utf-8 -*-
"""独立复核 R20-D-046/S1：按样本自身 identity 解析真实 scope，对比跨班口径。"""
import os, sys, json
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService

Q = "KRL 语言里声明全局变量要用哪个关键字？"
DB = "assets/real/library.db"

def run(label, scope, tv):
    s = RealLibraryRAGService(
        TrustedContext.from_session("u", "student", "TENANT-SYN", ["C1-SYN"], "T", "R"),
        db_path=DB, material_scope=scope, query_mode="baseline")
    r = s.search(Q, tv, top_k=5)
    ab = r.get("rag_multipath_abstain") or {}
    print("%-22s n=%-2d resolved=%-5s reason=%-24s abstain=%-5s code=%s"
          % (label, len(r["citations"]), r["resolved"], r["reason"],
             ab.get("abstain"), ab.get("code")))
    for c in r["citations"][:4]:
        print("        ", c["chunk_id"])
    return len(r["citations"])

print("=" * 78)
print("R20-D-046/S1  identity=C2-SYN  course=ROB-OP  answerable=False")
print("=" * 78)

# A 的错误口径：把 C1 班的 scope 扩大到包含所有课程（跨班越权）
a_scope = MaterialScope(course_codes=("ELEC", "RAG-V1", "ROB-OP", "PLAN-918", "ROB-OFL"))
na = run("A 口径(全量跨班)", a_scope, "TV-SYN-001")

# B 的正确口径：C2-SYN 班真实 scope（只有 ROB-OP），且必须用 TV-SYN-OTHER-CLASS
b_scope = MaterialScope(course_codes=("ROB-OP",))
nb = run("B 口径(C2 真实scope)", b_scope, "TV-SYN-OTHER-CLASS")

# 对照：C2 班用错 task_version（TV-SYN-001）会 fail-closed
nc = run("C2 scope+错误TV", b_scope, "TV-SYN-001")

print()
print("结论：A=%d 条引用 -> 计为「误答」；B=%d 条 -> 计为「正确拒答」" % (na, nb))
print("A 的 23/35 里这一条，实际是 C2 班越权看到了 C1 班资料所致")
