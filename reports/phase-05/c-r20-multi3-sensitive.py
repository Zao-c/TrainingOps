import sys, os, tempfile, sqlite3; sys.path.insert(0,".")
from src.agent.graph import build_graph
from src.agent.runner import make_runtime
from src.agent.checkpointer import memory_checkpointer
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.persistence.seed import SYN
DB="assets/real/library.db"
con = sqlite3.connect("file:"+DB+"?mode=ro", uri=True); con.row_factory = sqlite3.Row
ctx = TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN", ["C1-SYN"], "TRC","REQ")
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=build_scope(read_grants(DB),["C1-SYN"]))
tmp = tempfile.mkdtemp()
rt = make_runtime(os.path.join(tmp,"b.db"), fresh=True)
app = build_graph(rt, checkpointer=memory_checkpointer(), rag_service=svc)

def turn(q, tid):
    st = {"intent":"UNKNOWN","training_run_id":SYN["run_a"],
          "task_version_id":SYN["task_version"],"evidence_refs":[],
          "pending_proposal":None,"error_code":None,
          "node_exec_info":{"user_message":q}}
    return app.invoke(st, {"configurable":{"thread_id":tid}})

print("="*76)
print("多子问题（>=3）+ 敏感资料混入检查")
print("="*76)
cases = [
  "示教器是什么？二极管怎么理解？机器人报警 10036 怎么处理？",
  "示教器是什么？量子纠缠焊接机是什么？二极管整流滤波原理是什么？",
  "刷卡记录在哪里？耗材报销流程是什么？",   # 敏感资料主题（BLOCKED/NEEDS_REVIEW）
  "二极管整流滤波原理是什么？刷卡记录在哪里？",
]
for i, q in enumerate(cases):
    out = turn(q, "M%d" % i)
    info = out.get("node_exec_info") or {}
    rag = info.get("rag_search_output") or {}
    subs = rag.get("sub_questions") or []
    ids = out.get("evidence_refs") or []
    print()
    print("Q: %s" % q)
    print("  n_subs=%d n_ids=%d" % (len(subs), len(ids)))
    for s in subs:
        print("     [%s] answerable=%s ids=%d  %s" % (
            "有据" if s.get("answerable") else "无据",
            s.get("answerable"), len(s.get("chunk_ids") or []),
            str(s.get("sub_query"))[:34]))
    # 敏感资料检查：任何返回引用的 doc 必须 SAFE+indexed
    bad = 0
    for cid in ids:
        body = cid[5:] if cid.startswith("REAL-") else cid
        did = body.rsplit("-",1)[0]
        r = con.execute("select sensitive_status, extract_status from documents where doc_id=?", (did,)).fetchone()
        if r and (r["sensitive_status"] != "SAFE" or r["extract_status"] != "indexed"):
            bad += 1
            print("     SENSITIVE LEAK:", cid, r["sensitive_status"])
    print("     敏感资料泄漏 = %d" % bad)