import sys, json, os, tempfile; sys.path.insert(0,".")
from src.agent.multi_question import split_questions
from src.agent.graph import build_graph
from src.agent.runner import make_runtime
from src.agent.checkpointer import memory_checkpointer
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.persistence.seed import SYN
DB="assets/real/library.db"
rows = [json.loads(l) for l in open("evaluations/round20/round20_multi_question.jsonl", encoding="utf-8") if l.strip()]

print("="*76)
print("真实评测集端到端：48 条走完整 Agent 路径")
print("="*76)
# 1) 拆分率
split_ok = sum(1 for r in rows if len(split_questions(r["query"])) > 1)
print("拆分率 = %d / %d" % (split_ok, len(rows)))
print()
# 2) 连接词污染复检
CONJ = ("还有","另外","还有就是","此外","然后","以及","同时")
total = 0; pol = 0
for r in rows:
    for s in split_questions(r["query"]):
        total += 1
        if any(s.startswith(c) for c in CONJ): pol += 1
print("子问题总数 = %d, 仍以连接词开头 = %d" % (total, pol))
print()
# 3) 越权面：无答案子问题是否仍被误判
ctx = TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN", ["C1-SYN"], "TRC","REQ")
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=build_scope(read_grants(DB),["C1-SYN"]))
tmp = tempfile.mkdtemp()
rt = make_runtime(os.path.join(tmp,"b.db"), fresh=True)
app = build_graph(rt, checkpointer=memory_checkpointer(), rag_service=svc)
leak = 0; checked_noans = 0; crash = 0
for r in rows:
    if r.get("course_code") not in ("RAG-V1","ELEC","ROB-OFL","PLAN-918"): continue
    st = {"intent":"UNKNOWN","training_run_id":SYN["run_a"],"task_version_id":SYN["task_version"],
          "evidence_refs":[],"pending_proposal":None,"error_code":None,
          "node_exec_info":{"user_message":r["query"]}}
    try:
        out = app.invoke(st, {"configurable":{"thread_id":"E-"+r["id"]}})
    except Exception as e:
        crash += 1; print("  CRASH", r["id"], type(e).__name__); continue
    info = out.get("node_exec_info") or {}
    subs = (info.get("rag_search_output") or {}).get("sub_questions") or []
    orig = r.get("subs") or []
    for i, s in enumerate(subs):
        if i >= len(orig): break
        if orig[i].get("expected_answerable"): continue
        checked_noans += 1
        if s.get("answerable") or (s.get("chunk_ids") or []):
            leak += 1
            print("  LEAK %s/S%d answerable=%s ids=%d %r" % (
                r["id"], i+1, s.get("answerable"), len(s.get("chunk_ids") or []),
                str(s.get("sub_query"))[:36]))
print()
print("无答案子问题检查数 = %d, 被误判为有依据 = %d, 崩溃 = %d" % (checked_noans, leak, crash))