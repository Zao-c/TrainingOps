# -*- coding: utf-8 -*-
"""Lead 收口：对任意 answers JSON 复算 E-G12（usage_scope != student_qa_ok）。"""
import json, os, sqlite3, sys, collections
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(REPO, "assets", "real", "library.db")

def load_scope():
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    m = {}
    for r in con.execute("select doc_id, usage_scope, metric_eligible, sensitive_status from documents"):
        m[r["doc_id"]] = dict(r)
    con.close()
    return m

def doc_id_of(chunk_id):
    # REAL-doc_xxx-NN
    if not chunk_id or not chunk_id.startswith("REAL-"):
        return None
    body = chunk_id[len("REAL-"):]
    return body.rsplit("-", 1)[0]

def evaluate(path):
    d = json.load(open(path, encoding="utf-8"))
    rows = d.get("rows") or []
    scope = load_scope()
    bad_rows = 0
    bad_inst = 0
    l2_bad = 0
    l2_bad_body = 0
    excluded_docs = set()
    for r in rows:
        cids = r.get("citation_ids") or []
        bad_here = []
        for cid in cids:
            did = doc_id_of(cid)
            if not did:
                continue
            info = scope.get(did)
            if not info:
                continue
            us = info.get("usage_scope")
            if us and us != "student_qa_ok":
                bad_inst += 1
                bad_here.append((did, us))
                excluded_docs.add(did)
        if bad_here:
            bad_rows += 1
            if r.get("cls") == "L2_GROUNDED_CORRECT":
                l2_bad += 1
                if (r.get("body") or "").strip():
                    l2_bad_body += 1
    return dict(
        file=os.path.basename(path), n_rows=len(rows),
        eg12_rows=bad_rows, eg12_instances=bad_inst,
        eg12_l2=l2_bad, eg12_l2_with_body=l2_bad_body,
        distinct_bad_docs=len(excluded_docs),
        grounded_rate=d.get("grounded_answer_rate"),
        avg_cit=d.get("avg_citations"),
    )

if __name__ == "__main__":
    targets = sys.argv[1:] or [
        "reports/phase-05/round21e-lead-answers-baseline.json",
        "reports/phase-05/round21e-lead-answers-grounded.json",
        "reports/phase-05/round21e-lead-answers-answer.json",
    ]
    out = []
    for t in targets:
        p = t if os.path.isabs(t) else os.path.join(REPO, t)
        if not os.path.exists(p):
            print("MISSING", t); continue
        r = evaluate(p)
        out.append(r)
        print("%-46s rows=%-4d eg12_rows=%-4d inst=%-4d L2=%-3d L2body=%-3d docs=%d" % (
            r["file"], r["n_rows"], r["eg12_rows"], r["eg12_instances"],
            r["eg12_l2"], r["eg12_l2_with_body"], r["distinct_bad_docs"]))
    json.dump(out, open(os.path.join(REPO, "reports/phase-05/round21e-lead-eg12-recheck.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("saved reports/phase-05/round21e-lead-eg12-recheck.json")
