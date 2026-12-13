# -*- coding: utf-8 -*-
"""Lead 独立复算 A0-A4 五方案 + k 扫描。

口径（reports/phase-01/round21d-LEAD-gates.md §3）：
  raw_candidate_recall      = GT ∈ candidate_ids / 69 有答案子问题
  selected_evidence_recall  = GT ∈ 最终 citations / 69 有答案子问题
  average_citations_per_answer = 引用总数 / 69（answerable）与 / 104（all）

身份口径：按样本自己的 identity 建 scope，C1->TV-SYN-001, C2->TV-SYN-OTHER-CLASS。
"""
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

D = "evaluations/round20/round20_multi_question.jsonl"
DB = "assets/real/library.db"


def load_subs():
    out = []
    with open(D, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            s = json.loads(line)
            ident = list(s.get("identity") or ["C1-SYN"])
            for sub in s.get("subs") or []:
                q = sub.get("sub_query")
                if not q:
                    continue
                out.append({
                    "sample_id": s["id"],
                    "sub_id": sub.get("sub_id"),
                    "q": q,
                    "identity": ident,
                    "course": s.get("course_code"),
                    "answerable": bool(sub.get("expected_answerable")),
                    "gt": set(sub.get("expected_evidence") or []),
                })
    return out


def tv_for(identity):
    return "TV-SYN-OTHER-CLASS" if "C2-SYN" in " ".join(identity) else "TV-SYN-001"


def build_svcs(subs, cand, ans, sel):
    from src.contracts import Role, TrustedContext
    from src.rag.eval import runner
    from src.rag.library_service import RealLibraryRAGService

    grants = runner.read_grants(DB)
    cache = {}
    for s in subs:
        key = tuple(s["identity"])
        if key in cache:
            continue
        sc = runner.build_scope(grants, list(s["identity"]))
        ctx = TrustedContext.from_session("r21d-lead", Role.STUDENT, "T-SYN",
                                          list(s["identity"]), "t", "r")
        cache[key] = RealLibraryRAGService(
            ctx, db_path=DB, material_scope=sc, query_mode="baseline",
            candidate_k=cand, answer_citation_k=ans, evidence_select=sel)
    return cache


def cit_ids_of(res):
    out = set()
    for c in res.get("citations") or []:
        if not isinstance(c, dict):
            continue
        for k in ("citation_id", "chunk_id", "id"):
            v = c.get(k)
            if v:
                out.add(str(v))
                break
        d, u = c.get("doc_id"), c.get("unit_index")
        if d is not None and u is not None:
            out.add("REAL-%s-%s" % (d, u))
    return out


def run(subs, cand, ans, sel):
    svcs = build_svcs(subs, cand, ans, sel)
    per = []
    for s in subs:
        svc = svcs[tuple(s["identity"])]
        try:
            res = svc.search(s["q"], tv_for(s["identity"]), top_k=None)
        except Exception as exc:
            per.append({"sample_id": s["sample_id"], "sub_id": s["sub_id"],
                        "error": type(exc).__name__, "answerable": s["answerable"],
                        "n_citations": 0, "raw_hit": False, "cit_hit": False})
            continue
        cids = set(map(str, res.get("candidate_ids") or []))
        cset = cit_ids_of(res)
        ncit = len(res.get("citations") or [])
        gt = s["gt"]
        per.append({
            "sample_id": s["sample_id"], "sub_id": s["sub_id"],
            "identity": s["identity"], "course": s["course"],
            "answerable": s["answerable"],
            "n_candidates": res.get("n_candidates"), "n_citations": ncit,
            "raw_hit": bool(gt & cids), "cit_hit": bool(gt & cset), "gt_n": len(gt),
        })
    return per


def metrics(per):
    ans = [r for r in per if r["answerable"] and "error" not in r]
    allr = [r for r in per if "error" not in r]
    na, nall = len(ans), len(allr)
    raw = sum(1 for r in ans if r["raw_hit"])
    cit = sum(1 for r in ans if r["cit_hit"])
    tot = sum(r["n_citations"] for r in allr)
    return {
        "n_answerable": na, "n_all": nall,
        "raw_candidate_recall": round(raw / na, 4) if na else None, "raw_hit": raw,
        "selected_evidence_recall": round(cit / na, 4) if na else None, "cit_hit": cit,
        "avg_cit_over_answerable": round(tot / na, 4) if na else None,
        "avg_cit_over_all": round(tot / nall, 4) if nall else None,
        # 误拒 = 有答案子问题里 citations 为空（判据拒答 / 无证据）
        "false_abstention": sum(1 for r in ans if r["n_citations"] == 0),
        # GT 未命中不等于误拒：可能召回了别的（也正确）证据
        "gt_miss": na - cit,
        "errors": sum(1 for r in per if "error" in r),
    }


COMBOS = [
    ("A0", 3, 3, False),
    ("A1", 10, 10, False),
    ("A2", 10, 3, False),
    ("A3", 10, 3, True),
    ("A4", 10, 5, True),
]


def main():
    subs = load_subs()
    print("子问题总数:", len(subs), " 有答案:", sum(1 for s in subs if s["answerable"]))
    out = {"n_subs": len(subs), "combos": {}}
    for name, cand, ans, sel in COMBOS:
        per = run(subs, cand, ans, sel)
        m = metrics(per)
        out["combos"][name] = {"cand": cand, "ans": ans, "select": sel,
                               "metrics": m, "rows": per}
        print("%-6s cand=%-3d ans=%-3d sel=%-5s | raw=%.4f(%d) sel_recall=%.4f(%d) "
              "avg69=%.4f avg104=%.4f 误拒=%d err=%d"
              % (name, cand, ans, sel, m["raw_candidate_recall"], m["raw_hit"],
                 m["selected_evidence_recall"], m["cit_hit"],
                 m["avg_cit_over_answerable"], m["avg_cit_over_all"],
                 m["false_abstention"], m["errors"]))
    p = "reports/phase-05/round21d-lead-combos.json"
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print("saved", p)


if __name__ == "__main__":
    main()
