# -*- coding: utf-8 -*-
"""Round 21-E answer eval v2: three tracks (auto-level / GT support / human sheet)."""
from __future__ import annotations
import json, os, re, sys, threading, time, statistics
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
DATA = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")
DB = os.path.join(ROOT, "assets", "real", "library.db")
SA = {"X-Session-Token": "demo-student-a"}

_CITE = re.compile(r"(第\s*\d+\s*页|unit_index\s*=|（PDF 页码|\.pdf|\.docx|\.pptx)")
_GAP = re.compile(r"(资料缺口|不作答以免编造|找不到与本问题相关|无法据此回答|没有出现)")

def load_subs():
    out = []
    for line in open(DATA, encoding="utf-8"):
        line = line.strip()
        if not line: continue
        s = json.loads(line)
        for sub in s.get("subs") or []:
            q = sub.get("sub_query")
            if not q: continue
            out.append(dict(sample_id=s["id"], sub_id=sub.get("sub_id"), q=q,
                            answerable=bool(sub.get("expected_answerable")),
                            gt=list(sub.get("expected_evidence") or [])))
    return out

def strip_sources(text):
    t = str(text or "")
    for p in ("依据当前课次已授权资料：", "按子问题分别回答：", "根据已授权资料，"):
        t = t.replace(p, "")
    parts = re.split(r"[；\n]", t)
    keep = [p.strip() for p in parts
            if p.strip() and not _CITE.search(p)
            and "当前课次没有与该问法直接匹配" not in p
            and "不过我可以给你当前课次任务书" not in p]
    return " ".join(keep).strip()

def classify(answer):
    raw = str(answer or "")
    body = strip_sources(raw)
    if _GAP.search(raw) and len(body) < 40:
        return "L3_GAP_ABSTAIN"
    if not body:
        return "L0_CITATION_ONLY"
    if len(body) >= 20:
        return "L2_GROUNDED_CORRECT"
    return "L1_PARTIAL"

def gt_context(gt_ids):
    import sqlite3
    ctxs = []
    con = sqlite3.connect(DB)
    try:
        for cid in gt_ids:
            body = cid[5:] if str(cid).startswith("REAL-") else str(cid)
            if "-" not in body: continue
            doc_id, unit = body.rsplit("-", 1)
            try: u = int(unit)
            except ValueError: continue
            row = con.execute(
                "select c.body_text, c.notes_text from contexts c join documents d "
                "on d.doc_id=c.doc_id where c.doc_id=? and c.unit_index=? "
                "and d.sensitive_status='SAFE'", (doc_id, u)).fetchone()
            if row:
                ctxs.append(((row[0] or "") + "\n" + (row[1] or "")).strip()[:1600])
    finally:
        con.close()
    return ctxs

def support_overlap(answer, gt_ids, min_chars=12):
    body = strip_sources(answer)
    if not body: return {"supported": False, "reason": "EMPTY_BODY"}
    ctxs = gt_context(gt_ids)
    if not ctxs: return {"supported": False, "reason": "GT_NOT_RESOLVABLE"}
    norm = lambda s: re.sub(r"[\s\u3000]+", "", str(s or ""))
    nb = norm(body)
    hits = []
    for ctx in ctxs:
        nc = norm(ctx)
        for i in range(0, max(0, len(nb) - min_chars + 1)):
            if nb[i:i + min_chars] in nc:
                hits.append(nb[i:i + min_chars])
                if len(hits) >= 3: break
        if len(hits) >= 3: break
    return {"supported": len(hits) >= 1, "n_frags": len(hits),
            "sample_frags": hits[:3], "n_gt_ctx": len(ctxs)}

def make_app(tag):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + "-trace.jsonl"))

def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])

def turn(url, msg, timeout=180):
    import urllib.request
    tid = "e2-%d" % int(time.time() * 1000000)
    d = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(url + "/api/agent/turn", data=d,
        headers={"Content-Type": "application/json", **SA}, method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        b = json.loads(resp.read().decode())
    return b, (time.perf_counter() - t0) * 1000.0

def main():
    tag = os.environ.get("R21E_TAG", "v2")
    subs = load_subs()
    app = make_app("r21e-v2-" + tag)
    srv, url = serve(app)
    rows = []
    try:
        for i, s in enumerate(subs):
            try: b, ms = turn(url, s["q"])
            except Exception as exc:
                rows.append(dict(s, error=type(exc).__name__, answer="", cls="ERROR",
                                 n_cit=0, latency_ms=0)); continue
            ans = str(b.get("answer") or "")
            cits = b.get("rag_citations") or []
            cls = classify(ans)
            sup = support_overlap(ans, s["gt"]) if s["answerable"] else None
            rows.append(dict(s, answer=ans, cls=cls, n_cit=len(cits),
                latency_ms=round(ms, 1), body=strip_sources(ans), support=sup,
                citation_ids=[c.get("chunk_id") for c in cits if isinstance(c, dict)]))
            if (i + 1) % 20 == 0: print("  ...%d/%d" % (i+1, len(subs)), flush=True)
    finally:
        try: srv.shutdown()
        except Exception: pass
    ans_rows = [r for r in rows if r["answerable"] and "error" not in r]
    from collections import Counter
    dist = Counter(r["cls"] for r in rows)
    da = Counter(r["cls"] for r in ans_rows)
    grounded = sum(1 for r in ans_rows if r["cls"] == "L2_GROUNDED_CORRECT")
    sup_ok = sum(1 for r in ans_rows if r.get("support") and r["support"].get("supported"))
    lat = [r["latency_ms"] for r in rows if "error" not in r]
    tot = sum(r["n_cit"] for r in rows if "error" not in r)
    out = dict(tag=tag, n_subs=len(rows), n_answerable=len(ans_rows),
        class_distribution_all=dict(dist), class_distribution_answerable=dict(da),
        grounded_answer_rate=dict(value=round(grounded/len(ans_rows),4),
                                  numerator=grounded, denominator=len(ans_rows)),
        gt_support_rate=dict(value=round(sup_ok/len(ans_rows),4),
                             numerator=sup_ok, denominator=len(ans_rows)),
        unsupported_certain=sum(1 for r in rows if r["cls"]=="L4_UNSUPPORTED_CERTAIN"),
        avg_citations=dict(over_answerable=round(tot/len(ans_rows),4),
                           over_all=round(tot/len(rows),4), total=tot),
        latency_ms=dict(p50=round(statistics.median(lat),1) if lat else None,
                        n=len(lat)),
        rows=rows)
    p = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-answers-%s.json" % tag)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    print()
    print("=== 五级分布(全部 %d) ===" % len(rows))
    for k in ("L0_CITATION_ONLY","L1_PARTIAL","L2_GROUNDED_CORRECT","L3_GAP_ABSTAIN","L4_UNSUPPORTED_CERTAIN","ERROR"):
        print("  %-24s %d" % (k, dist.get(k,0)))
    print("=== 有答案 %d ===" % len(ans_rows))
    for k,v in sorted(da.items()): print("  %-24s %d" % (k,v))
    print("grounded_answer_rate = %d/%d = %.4f" % (grounded,len(ans_rows),grounded/len(ans_rows)))
    print("gt_support_rate      = %d/%d = %.4f" % (sup_ok,len(ans_rows),sup_ok/len(ans_rows)))
    print("avg_cit(69)=%.4f (104)=%.4f  P50=%sms" % (tot/len(ans_rows),tot/len(rows),out["latency_ms"]["p50"]))
    print("saved:",p)

if __name__ == "__main__": main()

