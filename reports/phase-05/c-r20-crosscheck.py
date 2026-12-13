import sys, os, tempfile, sqlite3; sys.path.insert(0,".")
from src.agent.graph import build_graph
from src.agent.runner import make_runtime
from src.agent.checkpointer import memory_checkpointer
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.persistence.seed import SYN
DB="assets/real/library.db"
con = sqlite3.connect("file:"+DB+"?mode=ro", uri=True); con.row_factory=sqlite3.Row

def graph_for(cls):
    ctx = TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN", [cls], "TRC","REQ")
    svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=build_scope(read_grants(DB),[cls]))
    tmp = tempfile.mkdtemp()
    rt = make_runtime(os.path.join(tmp,"b.db"), fresh=True)
    return build_graph(rt, checkpointer=memory_checkpointer(), rag_service=svc), svc

def turn(app, q, tid):
    st = {"intent":"UNKNOWN","training_run_id":SYN["run_a"],
          "task_version_id":SYN["task_version"],"evidence_refs":[],
          "pending_proposal":None,"error_code":None,
          "node_exec_info":{"user_message":q}}
    return app.invoke(st, {"configurable":{"thread_id":tid}})

print("="*76)
print("第 1/2/3 项：跨班双向 + 独立授权 + 相似资料（复合问句）")
print("="*76)
qs_c1 = ["二极管整流滤波的原理是什么？工业机器人操作与编程的示教器项目怎么做？",
         "示教器是什么？ROB-OP 的题库答案是什么？",
         "整流滤波稳压如何理解？工业机器人操作与编程第二次课教案是什么？"]
app1, svc1 = graph_for("C1-SYN")
scope1 = svc1.material_scope
viol = 0
for i, q in enumerate(qs_c1):
    out = turn(app1, q, "C1-%d"%i)
    ids = out.get("evidence_refs") or []
    for cid in ids:
        body = cid[5:] if cid.startswith("REAL-") else cid
        did = body.rsplit("-",1)[0]
        r = con.execute("select course_code from documents where doc_id=?", (did,)).fetchone()
        cc = r["course_code"] if r else None
        ok = cc in scope1.course_codes or did in scope1.doc_ids or did in scope1.shared_doc_ids
        if not ok:
            viol += 1; print("  VIOLATION:", cid, cc)
    print("  C1 q%d: n_ids=%d %s" % (i, len(ids), "ok" if not viol else "VIOLATION"))
print("  C1 越权条数 =", viol)

app2, svc2 = graph_for("C2-SYN")
scope2 = svc2.material_scope
viol2 = 0
qs_c2 = ["工业机器人操作与编程的示教器是什么？电子技术的整流滤波原理是什么？",
         "示教器怎么配置？二极管单向导电是什么？"]
for i, q in enumerate(qs_c2):
    out = turn(app2, q, "C2-%d"%i)
    for cid in (out.get("evidence_refs") or []):
        body = cid[5:] if cid.startswith("REAL-") else cid
        did = body.rsplit("-",1)[0]
        r = con.execute("select course_code from documents where doc_id=?", (did,)).fetchone()
        cc = r["course_code"] if r else None
        ok = cc in scope2.course_codes or did in scope2.doc_ids or did in scope2.shared_doc_ids
        if not ok:
            viol2 += 1; print("  VIOLATION:", cid, cc)
print("  C2 越权条数 =", viol2)

print()
print("="*76)
print("第 4 项：每条引用可回查")
print("="*76)
bad = 0
for cid in (turn(app1, qs_c1[0], "V1").get("evidence_refs") or []):
    body = cid[5:] if cid.startswith("REAL-") else cid
    did, unit = body.rsplit("-",1)
    r = con.execute("select rel_path from documents where doc_id=?", (did,)).fetchone()
    c2 = con.execute("select unit_kind from contexts where doc_id=? and unit_index=?", (did, int(unit))).fetchone()
    if r is None or c2 is None:
        bad += 1; print("  UNTRACEABLE:", cid)
print("  不可回查条数 =", bad)