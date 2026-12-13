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

def build(cls):
    ctx = TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN", [cls], "TRC","REQ")
    svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=build_scope(read_grants(DB),[cls]))
    tmp = tempfile.mkdtemp()
    rt = make_runtime(os.path.join(tmp,"b.db"), fresh=True)
    return build_graph(rt, checkpointer=memory_checkpointer(), rag_service=svc), svc

app, svc = build("C1-SYN")
q = "二极管整流滤波的原理是什么？示教器是什么？机器人报警 10036 怎么处理？"
st = {"intent":"UNKNOWN","training_run_id":SYN["run_a"],"task_version_id":SYN["task_version"],
      "evidence_refs":[],"pending_proposal":None,"error_code":None,
      "node_exec_info":{"user_message":q}}
out = app.invoke(st, {"configurable":{"thread_id":"VR1"}})
info = out.get("node_exec_info") or {}
rag = info.get("rag_search_output") or {}
subs = rag.get("sub_questions") or []
ver = info.get("rag_verification") or {}
print("="*74)
print("每个子问题独立 verify_citations 验证")
print("="*74)
print("n_subs =", len(subs))
print("rag_verification.mode =", ver.get("mode"))
print("rag_verification.all_resolved =", ver.get("all_resolved"))
print("rag_verification.sub_questions =", len(ver.get("sub_questions") or []))
print()
for i, s in enumerate(subs, 1):
    ids = list(s.get("chunk_ids") or [])
    sq = str(s.get("sub_query") or "")
    print("  sub%d: %s" % (i, sq[:34]))
    print("       answerable=%s ids=%d" % (s.get("answerable"), len(ids)))
    if ids:
        v = svc.verify_citations(ids)
        print("       独立回查: all_resolved=%s resolved=%d/%d" % (
            v["all_resolved"], v["resolved_count"], v["checked"]))
        # 交叉检查：sub_i 的引用不得出现在 sub_j
        for j, t in enumerate(subs, 1):
            if i == j: continue
            other = set(t.get("chunk_ids") or [])
            overlap = set(ids) & other
            if overlap:
                print("       !! 与 sub%d 引用重叠: %r" % (j, list(overlap)[:2]))
print()
print("evidence_refs 总数 =", len(out.get("evidence_refs") or []))
print("各 sub chunk_ids 总和 =", sum(len(s.get("chunk_ids") or []) for s in subs))