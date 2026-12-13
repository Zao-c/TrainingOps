# -*- coding: utf-8 -*-
"""Round 21-E Agent A 最终证据采集：5 用例 + citation_only 逐字节等价。"""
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

def ctx_for(c):
    return TrustedContext.from_session("probe", Role.STUDENT, "T-SYN", c,
                                       "probe-trace", "probe-request")
def tv_for(c):
    return sorted(CourseRAGService(build_syn_index(), ctx_for(c))
                  .derive_allowed_task_versions())[0]

CASES = [
    ("1 时序电路分析要写出哪几种方程", "时序电路分析要写出哪几种方程", ["C1-SYN"]),
    ("2 雷雨天巡视高压设备要穿什么", "雷雨天巡视高压设备要穿什么", ["C1-SYN"]),
    ("3 EtherCAT 从站数量上限是多少", "EtherCAT 从站数量上限是多少", ["C1-SYN"]),
    ("4 LM317 最大输出电流是多少", "LM317 最大输出电流是多少", ["C1-SYN"]),
    ("5 工业机器人坐标系设置操作步骤", "工业机器人坐标系设置操作步骤", ["C2-SYN"]),
]

out = []
for tag, q, classes in CASES:
    svc = RealLibraryRAGService(ctx_for(classes), db_path=REAL_DB,
                                material_scope=runner.build_scope(grants, classes),
                                query_mode="baseline",
                                candidate_k=10, answer_citation_k=5)
    cites = svc.search(q, tv_for(classes)).get("citations") or []
    res = A.generate_grounded_answer(q, cites)
    ev = [{"evidence_id": c["chunk_id"], "title": c.get("title"),
           "locator": c.get("locator"), "reason": c.get("reason"),
           "summary": str(c.get("title")) + "（" + str(c.get("locator")) + "）"}
          for c in cites]
    legacy = "依据当前课次已授权资料：" + "；".join(e["summary"] for e in ev)
    assert legacy == A.format_citation_only(ev), "citation_only 逐字节不等价！"
    rec = {"case": tag, "query": q, "n_citations": len(cites),
           "level": res["level"], "enum_items": res["enum_items"],
           "gap": res["gap"], "answer": res["answer"],
           "n_claims": len(res["claims"]),
           "claim_chunk_ids": [c["chunk_id"] for c in res["claims"]],
           "dropped": res["dropped"],
           "citation_only_text": legacy[:160]}
    out.append(rec)
    print("=" * 76)
    print(rec["case"])
    print("  n_citations=%d  level=%s" % (rec["n_citations"], rec["level"]))
    print("  enum_items=%s" % rec["enum_items"])
    print("  gap=%s" % rec["gap"])
    print("  n_claims=%d  chunk_ids=%s" % (rec["n_claims"], rec["claim_chunk_ids"]))
    print("  dropped=%s" % rec["dropped"][:2])
    print("  ANSWER: %s" % rec["answer"][:400])
    print("  CITATION_ONLY(逐字节等价校验通过): %s" % rec["citation_only_text"])

p = os.path.join(ROOT, "reports", "phase-01", "round21e-a-cases.json")
os.makedirs(os.path.dirname(p), exist_ok=True)
with open(p, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print("\nWROTE", p)
