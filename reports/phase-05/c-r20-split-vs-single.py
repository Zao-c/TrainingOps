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
ctx = TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN", ["C1-SYN"], "TRC","REQ")
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=build_scope(read_grants(DB),["C1-SYN"]))

print("="*78)
print("关键对比：拆分路径 vs 单问题路径，误判率是否被放大")
print("="*78)
# 直接服务层测：单问题形态（不走拆分）
base_leak = 0; base_checked = 0
base_leaks = []
for r in rows:
    for i, s in enumerate(r.get("subs") or []):
        if s.get("expected_answerable"): continue
        q = s.get("sub_query") or ""
        if not q: continue
        base_checked += 1
        res = svc.search(q, "TV-SYN-001", top_k=3)
        if res["citations"]:
            base_leak += 1
            base_leaks.append((r["id"], "S%d" % (i+1), q[:34]))
print()
print("[单问题基线] 直接 search(sub_query)，不经过拆分")
print("  检查数 = %d, 误判 = %d (%.1f%%)" % (base_checked, base_leak, 100.0*base_leak/max(1,base_checked)))

# 拆分路径：走完整 Agent 图
tmp = tempfile.mkdtemp()
rt = make_runtime(os.path.join(tmp,"b.db"), fresh=True)
app = build_graph(rt, checkpointer=memory_checkpointer(), rag_service=svc)
split_leak = 0; split_checked = 0
split_leaks = []
for r in rows:
    if r.get("course_code") not in ("RAG-V1","ELEC","ROB-OFL","PLAN-918"): continue
    st = {"intent":"UNKNOWN","training_run_id":SYN["run_a"],"task_version_id":SYN["task_version"],
          "evidence_refs":[],"pending_proposal":None,"error_code":None,
          "node_exec_info":{"user_message":r["query"]}}
    out = app.invoke(st, {"configurable":{"thread_id":"CMP-"+r["id"]}})
    info = out.get("node_exec_info") or {}
    subs = (info.get("rag_search_output") or {}).get("sub_questions") or []
    orig = r.get("subs") or []
    for i, s in enumerate(subs):
        if i >= len(orig): break
        if orig[i].get("expected_answerable"): continue
        split_checked += 1
        if s.get("answerable") or (s.get("chunk_ids") or []):
            split_leak += 1
            split_leaks.append((r["id"], "S%d" % (i+1), str(s.get("sub_query"))[:34]))
print()
print("[拆分路径] 完整 Agent 图（含拆分 + 独立判定）")
print("  检查数 = %d, 误判 = %d (%.1f%%)" % (split_checked, split_leak, 100.0*split_leak/max(1,split_checked)))
print()
print("="*78)
print("结论：拆分 %s 放大既有缺陷" % ("**没有**" if split_leak <= base_leak else "**放大了**"))
print("="*78)
print("  单问题基线误判 = %d / %d" % (base_leak, base_checked))
print("  拆分后误判     = %d / %d" % (split_leak, split_checked))
# 逐条对比：同一子问题两条路径是否一致
bmap = {(a,b): True for a,b,_ in base_leaks}
smap = {(a,b): True for a,b,_ in split_leaks}
only_base = [k for k in bmap if k not in smap]
only_split = [k for k in smap if k not in bmap]
print()
print("  仅单问题误判（拆分反而修好了）= %d" % len(only_base))
print("  仅拆分误判（拆分引入的新问题）= %d %r" % (len(only_split), only_split[:5]))