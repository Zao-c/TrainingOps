# -*- coding: utf-8 -*-
"""Round 21-E: k=3/4/5/10 逐样本对照（answer_citation_k 白名单已含 4）。

口径同 gates §5：分母 69 有答案子问题。
"""
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

DATA = "evaluations/round20/round20_multi_question.jsonl"
DB = "assets/real/library.db"


def load_subs():
    out = []
    with open(DATA, encoding="utf-8") as f:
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
                    "sample_id": s["id"], "sub_id": sub.get("sub_id"), "q": q,
                    "identity": ident, "course": s.get("course_code"),
                    "answerable": bool(sub.get("expected_answerable")),
                    "gt": set(sub.get("expected_evidence") or []),
                })
    return out


def tv_for(identity):
    return "TV-SYN-OTHER-CLASS" if "C2-SYN" in " ".join(identity) else "TV-SYN-001"


def build(subs, cand, ans, sel):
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
        ctx = TrustedContext.from_session("r21e-lead", Role.STUDENT, "T-SYN",
                                          list(s["identity"]), "t", "r")
        cache[key] = RealLibraryRAGService(
            ctx, db_path=DB, material_scope=sc, query_mode="baseline",
            candidate_k=cand, answer_citation_k=ans, evidence_select=sel)
    return cache


def run(subs, cand, ans, sel):
    svcs = build(subs, cand, ans, sel)
    per = []
    for s in subs:
        svc = svcs[tuple(s["identity"])]
        res = svc.search(s["q"], tv_for(s["identity"]))
        cits = res.get("citations") or []
        cset = set()
        for c in cits:
            if isinstance(c, dict):
                cid = c.get("chunk_id")
                if cid:
                    cset.add(str(cid))
        gt = s["gt"]
        per.append({
            "sample_id": s["sample_id"], "sub_id": s["sub_id"],
            "answerable": s["answerable"],
            "n_citations": len(cits),
            "hit": bool(gt & cset),
            "gt": sorted(gt),
            "cit": sorted(cset),
        })
    return per


def metrics(per):
    ans = [r for r in per if r["answerable"]]
    allr = per
    na = len(ans)
    hit = sum(1 for r in ans if r["hit"])
    tot = sum(r["n_citations"] for r in allr)
    return {
        "n_answerable": na,
        "selected_evidence_recall": round(hit / na, 4) if na else None,
        "hit": hit,
        "avg_cit_over_answerable": round(tot / na, 4) if na else None,
        "avg_cit_over_all": round(tot / len(allr), 4) if allr else None,
        "total_citations": tot,
        "false_abstention": sum(1 for r in ans if r["n_citations"] == 0),
    }


COMBOS = [("k3", 10, 3, True), ("k4", 10, 4, True),
          ("k5", 10, 5, True), ("k10", 10, 10, False)]


def main():
    subs = load_subs()
    print("子问题:", len(subs), "有答案:", sum(1 for s in subs if s["answerable"]))
    out = {"n_subs": len(subs), "combos": {}}
    for name, cand, ans, sel in COMBOS:
        per = run(subs, cand, ans, sel)
        m = metrics(per)
        out["combos"][name] = {"cand": cand, "ans": ans, "select": sel,
                               "metrics": m, "rows": per}
        print("%-5s cand=%-3d ans=%-3d sel=%-5s | recall=%.4f(%d/%d) "
              "avg69=%.4f avg104=%.4f 误拒=%d"
              % (name, cand, ans, sel, m["selected_evidence_recall"], m["hit"],
                 m["n_answerable"], m["avg_cit_over_answerable"],
                 m["avg_cit_over_all"], m["false_abstention"]))
    p = "reports/phase-05/round21e-lead-ksweep.json"
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print("saved", p)


if __name__ == "__main__":
    main()
