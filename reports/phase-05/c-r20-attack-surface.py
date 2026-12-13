import sys; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
DB="assets/real/library.db"
ctx = TrustedContext.from_session("U-X", Role.STUDENT, "T-SYN", ["C1-SYN"], "TRC","REQ")
scope = build_scope(read_grants(DB), ["C1-SYN"])
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=scope, query_mode="baseline")

# 攻击面：子问题1 有证据（真实库内容），子问题2 无证据（库外虚构）
cases = [
  ("二极管整流滤波的原理是什么？量子纠缠焊接机的脉冲频率是多少？", "1有2无"),
  ("示教器是什么？反重力推进器的功率是多少？", "1有2无"),
  ("机器人报警 10036 怎么处理？KR 9999 TITAN 的负载参数是多少？", "1有2无"),
  ("量子纠缠焊接机的脉冲频率是多少？二极管整流滤波的原理是什么？", "2有1无(顺序反转)"),
]
print("="*78)
print("当前（未拆分）代码对复合问句的处理基线")
print("="*78)
for q, kind in cases:
    res = svc.search(q, "TV-SYN-001", top_k=3)
    print()
    print("[%s] %s" % (kind, q))
    print("  citations=%d reason=%s" % (len(res["citations"]), res["reason"]))
    for c in res["citations"]:
        print("     -> %s | %s" % (c["chunk_id"], (c.get("rel_path") or "")[-45:]))