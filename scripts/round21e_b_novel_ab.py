# -*- coding: utf-8 -*-
"""P3 方案对照（同一进程，真实检索）：A=修复前 / B=接缝跳过 / C=零核变体。

判据只应在 novel-term 分支上有差异；数据集 round20 开发集 104 子问句。
"""
import os, sys, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

DB = os.path.join(ROOT, "assets", "real", "library.db")
SCOPE = ("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")
CASES = []
for line in open(os.path.join(ROOT,"evaluations","round20","round20_multi_question.jsonl"), encoding="utf-8"):
    if not line.strip(): continue
    d = json.loads(line)
    for s in d.get("subs") or []:
        CASES.append((d["id"], s["sub_id"], s["sub_query"], bool(s.get("expected_answerable"))))

def run_all():
    rows=[]
    for sid,sub,q,ans in CASES:
        svc = RealLibraryRAGService(
            TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
            db_path=DB, material_scope=MaterialScope(course_codes=SCOPE))
        r = svc.search(q,"TV-SYN-001",top_k=None)
        ab = r.get("rag_multipath_abstain") or {}
        rows.append({"id":sid,"sub":sub,"q":q,"ans":ans,"n":len(r.get("citations") or []),
                     "abstain":bool(ab.get("abstain")),"code":ab.get("code")})
    return rows

def show(tag, rows):
    ans=[r for r in rows if r["ans"]]; noa=[r for r in rows if not r["ans"]]
    fa=[r for r in ans if r["abstain"]]; wa=[r for r in noa if not r["abstain"]]
    print("%-22s 误拒=%2d/%2d  误答=%2d/%2d  引用总数=%d" % (
        tag, len(fa), len(ans), len(wa), len(noa), sum(r["n"] for r in rows)))
    return fa, wa

# B = 当前 HEAD（接缝跳过）
b = run_all(); bfa, bwa = show("B 接缝跳过(当前)", b)

# A = 修复前：关闭剥接缝
old = RET._seam_trimmed_seg
RET._seam_trimmed_seg = lambda seg, raw, end, df_fn, seam_df=RET.SEAM_TRIM_DF: seg
try:
    a = run_all(); afa, awa = show("A 修复前", a)
finally:
    RET._seam_trimmed_seg = old

print("\nA 的 novel 误拒：")
for r in afa:
    if r["code"] == "NOVEL_TERM_NOT_IN_CORPUS":
        print("   %-12s %-4s %s" % (r["id"], r["sub"], r["q"][:56]))
print("\nB 的 novel 误拒：")
for r in bfa:
    if r["code"] == "NOVEL_TERM_NOT_IN_CORPUS":
        print("   %-12s %-4s %s" % (r["id"], r["sub"], r["q"][:56]))

ka = {(r["id"],r["sub"]): r for r in a}
print("\nB 相对 A 的判定变化：")
for r in b:
    o = ka[(r["id"],r["sub"])]
    if o["abstain"] != r["abstain"]:
        print("   %-12s %-4s ans=%-5s %s -> %s | %s" % (
            r["id"], r["sub"], r["ans"], o["code"], r["code"], r["q"][:44]))

json.dump({"A": [r for r in a], "B": [r for r in b]},
          open(os.path.join(ROOT,"reports","phase-01","round21e-b-novel-ab.json"),"w",encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("\n-> reports/phase-01/round21e-b-novel-ab.json")
