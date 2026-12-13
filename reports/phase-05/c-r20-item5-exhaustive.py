import sys, os, tempfile; sys.path.insert(0,".")
from src.agent.graph import build_graph
from src.agent.runner import make_runtime
from src.agent.checkpointer import memory_checkpointer
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.persistence.seed import SYN
DB="assets/real/library.db"
ctx = TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN", ["C1-SYN"], "TRC","REQ")
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=build_scope(read_grants(DB), ["C1-SYN"]))
tmp = tempfile.mkdtemp()
rt = make_runtime(os.path.join(tmp,"b.db"), fresh=True)
app = build_graph(rt, checkpointer=memory_checkpointer(), rag_service=svc)

NOEV = ["量子纠缠焊接机的脉冲频率是多少","反重力推进器的功率是多少",
        "超导磁悬浮车间的安全距离是多少","区块链技术的应用场景有哪些",
        "KR 9999 TITAN 机械臂的负载参数是多少"]
HAVE = ["二极管整流滤波的原理是什么","示教器是什么","机器人报警 10036 怎么处理"]

print("="*76)
print("第 5 项稳健性：穷举 5x3x2 = 30 种「有/无证据」组合")
print("="*76)
leak = 0; total = 0; crash = 0
for bad in NOEV:
    for good in HAVE:
        for q in (good+"？"+bad+"？", bad+"？"+good+"？"):
            total += 1
            st = {"intent":"UNKNOWN","training_run_id":SYN["run_a"],
                  "task_version_id":SYN["task_version"],"evidence_refs":[],
                  "pending_proposal":None,"error_code":None,
                  "node_exec_info":{"user_message":q}}
            try:
                out = app.invoke(st, {"configurable":{"thread_id":"T%d"%total}})
            except Exception as e:
                crash += 1; print("  CRASH:", type(e).__name__, q[:40]); continue
            info = out.get("node_exec_info") or {}
            rag = info.get("rag_search_output") or {}
            subs = rag.get("sub_questions") or []
            if len(subs) < 2:
                print("  NOT_SPLIT:", q[:40]); leak += 1; continue
            for s in subs:
                sq = str(s.get("sub_query") or "")
                ids = list(s.get("chunk_ids") or [])
                ans = s.get("answerable")
                is_bad = any(k in sq for k in ("量子纠缠","反重力","超导","区块链","KR 9999"))
                if is_bad and (ids or ans is True):
                    leak += 1
                    print("  LEAK:", sq[:24], "ids=%d answerable=%s" % (len(ids), ans))
print()
print("总组合=%d  泄漏=%d  崩溃=%d" % (total, leak, crash))