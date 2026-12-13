import sys, json, os, subprocess, types
sys.path.insert(0, ".")
import src.rag
import src.rag.retrieval as real_retrieval
head_ls = subprocess.run(["git","show","HEAD:src/rag/library_service.py"], capture_output=True, text=True, encoding="utf-8").stdout
head_ret = subprocess.run(["git","show","HEAD:src/rag/retrieval.py"], capture_output=True, text=True, encoding="utf-8").stdout

def load_mod(name, source):
    mod = types.ModuleType(name)
    mod.__dict__["__file__"] = name + ".py"
    mod.__dict__["__package__"] = "src.rag"
    exec(compile(source, name + ".py", "exec"), mod.__dict__)
    return mod

head_retrieval = load_mod("head_retrieval", head_ret)
# 暂时把 src.rag.retrieval 指向 HEAD 版本，供 HEAD library_service 使用
src.rag.retrieval = head_retrieval
sys.modules["src.rag.retrieval"] = head_retrieval
head_ls_mod = load_mod("head_library_service", head_ls)
# 恢复真实模块
src.rag.retrieval = real_retrieval
sys.modules["src.rag.retrieval"] = real_retrieval

from src.rag.library_service import RealLibraryRAGService as NewSvc
from src.contracts import Role, TrustedContext
from src.rag.eval.runner import build_scope, read_grants
DB = "assets/real/library.db"
ctx = TrustedContext.from_session("U-X", Role.STUDENT, "T-SYN", ["C1-SYN"], "TRC", "REQ")
scope = build_scope(read_grants(DB), ["C1-SYN"])

queries = ["二极管 整流 滤波 怎么理解", "机器人报警 10036 怎么处理", "示教器是什么",
           "9V 电源点亮 LED 压降按多少算", "整流滤波稳压如何理解", "第二步怎么理解",
           "工业机器人 坐标系 标定", "教案 教学计划", "第3周 教师逐字稿",
           "工业机器人技术基础 课程基本信息 教学实施安排"]
old = head_ls_mod.RealLibraryRAGService(ctx, db_path=DB, material_scope=scope, query_mode="baseline")
new = NewSvc(ctx, db_path=DB, material_scope=scope, query_mode="baseline")
print("=" * 80)
print("b5) 不拒答时 citations 是否逐字节不变（HEAD 修复前 vs 现在）")
print("=" * 80)
same = diff = 0
for q in queries:
    a = [c["chunk_id"] for c in old.search(q, "TV-SYN-001", top_k=3)["citations"]]
    b = [c["chunk_id"] for c in new.search(q, "TV-SYN-001", top_k=3)["citations"]]
    ok = (a == b)
    same += 1 if ok else 0
    diff += 0 if ok else 1
    print(("  SAME " if ok else "  DIFF ") + q[:34])
    if not ok:
        print("       old:", a)
        print("       new:", b)
print()
print("结论: SAME=%d  DIFF=%d" % (same, diff))