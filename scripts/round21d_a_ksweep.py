# -*- coding: utf-8 -*-
"""精选误删 GT 的 k 扫描（真实服务检索，非落盘快照），并给出与 C 的口径差异说明。

C 的 round21d-c-select-audit.json 用 k=10 —— 10 条候选全数保留，等于**没有
选择压力**，所以 dropped=0 是必然结果，不能用来证明「精选不误删 GT」。
本脚本用同一批真实检索结果分别扫 k=3/5/10，把误删真实暴露出来。
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService
from src.rag import evidence_select as ES

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(REPO, "assets", "real", "library.db")
DATA = os.path.join(REPO, "evaluations", "round20", "round20_multi_question.jsonl")

subs = []
for line in open(DATA, encoding="utf-8"):
    if not line.strip(): continue
    r = json.loads(line)
    for s in r["subs"]:
        subs.append({"sample_id": r["id"], "sub_id": s["sub_id"],
                     "identity": tuple(r["identity"]), "q": s["sub_query"],
                     "answerable": bool(s["expected_answerable"]),
                     "expected": list(s.get("expected_evidence") or [])})
grants = runner.read_grants(DB)
cache = {}
def svc_for(ident):
    if ident not in cache:
        ctx = TrustedContext.from_session("r21d-kscan", Role.STUDENT, "T-SYN",
                                          list(ident), "t", "r")
        tv = sorted(CourseRAGService(build_syn_index(), ctx)
                    .derive_allowed_task_versions())[0]
        s = RealLibraryRAGService(ctx, db_path=DB,
                                  material_scope=runner.build_scope(grants, list(ident)),
                                  query_mode="baseline", candidate_k=10,
                                  answer_citation_k=10, evidence_select=False)
        cache[ident] = (s, tv)
    return cache[ident]

ans = [s for s in subs if s["answerable"]]
print("有答案子问题 %d（分母）" % len(ans))
results = {}
for k in (3, 5, 10):
    hit = dropped = 0
    drop_list = []
    for s in ans:
        svc, tv = svc_for(s["identity"])
        res = svc.search(s["q"], tv, top_k=10)   # 候选 10 条（判据已放行）
        cits = list(res.get("citations") or [])
        if not cits:
            continue
        exp = set(s["expected"])
        sel = ES.select_evidence(s["q"], cits, k=k)
        sel_ids = {c["chunk_id"] for c in sel["selected"]}
        cand_ids = {c["chunk_id"] for c in cits}
        in_cand = bool(exp & cand_ids)
        in_sel = bool(exp & sel_ids)
        hit += in_sel
        if in_cand and not in_sel:
            dropped += 1
            drop_list.append("%s/%s" % (s["sample_id"], s["sub_id"]))
    results[k] = {"selected_evidence_hit": hit, "n": len(ans),
                  "recall": round(hit/float(len(ans)), 4),
                  "gt_dropped": dropped, "dropped_rate": round(dropped/float(len(ans)), 4),
                  "dropped_samples": drop_list}
    print("k=%-2d  selected_evidence_recall = %d/%d = %.4f   误删GT = %d/%d = %.4f"
          % (k, hit, len(ans), hit/float(len(ans)), dropped, len(ans),
             dropped/float(len(ans))))

out = os.path.join(REPO, "reports", "phase-05", "round21d-a-ksweep.json")
json.dump({"denominator": "answerable_subs=%d" % len(ans), "results": results,
           "note": "C 的 select-audit 用 k=10（无选择压力），dropped=0 是必然；"
                   "本表用 k=3/5 暴露真实误删"},
          open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("\n写入 %s" % out)
