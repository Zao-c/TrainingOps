# -*- coding: utf-8 -*-
"""E-G18：默认配置下，改动后行为与 Round 21-E 之前逐字节等价。

方法：清除所有 R21E 开关环境变量，跑 104 子问题，
比对 answer / citation ids 与基线文件 round21e-lead-answers-v2-baseline.json。
"""
import json, os, sys, threading, time
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

from src.api.app import V2Application, make_server

ROOT = "."
EV = os.path.join("reports", "phase-01", "test-evidence")
SA = {"X-Session-Token": "demo-student-a"}
DATA = "evaluations/round20/round20_multi_question.jsonl"

for k in ("V2_RAG_ANSWER_MODE", "V2_RAG_CANDIDATE_K",
          "V2_RAG_ANSWER_CITATION_K", "V2_RAG_EVIDENCE_SELECT",
          "V2_RAG_EXCLUDE_ARCHIVE", "V2_EVIDENCE_DIM_CHECK"):
    os.environ.pop(k, None)

def load():
    out = []
    for line in open(DATA, encoding="utf-8"):
        line = line.strip()
        if not line: continue
        s = json.loads(line)
        for sub in s.get("subs") or []:
            q = sub.get("sub_query")
            if q: out.append((s["id"], sub.get("sub_id"), q))
    return out

def turn(url, msg):
    import urllib.request
    tid = "eq-%d" % int(time.time() * 1000000)
    d = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(url + "/api/agent/turn", data=d,
        headers={"Content-Type": "application/json", **SA}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as resp:
        b = json.loads(resp.read().decode())
    return b

def main():
    subs = load()
    stamp = "eq-%d" % int(time.time() * 1000)
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:" + str(srv.server_address[1])
    cur = {}
    try:
        for i, (sid, sub, q) in enumerate(subs):
            b = turn(url, q)
            cur["%s/%s" % (sid, sub)] = {
                "answer": str(b.get("answer") or ""),
                "cids": sorted([c.get("chunk_id") for c in (b.get("rag_citations") or [])
                                if isinstance(c, dict)]),
            }
            if (i + 1) % 25 == 0: print("  ...%d" % (i+1), flush=True)
    finally:
        try: srv.shutdown()
        except Exception: pass
    base = json.load(open("reports/phase-05/round21e-lead-answers-v2-baseline.json",
                          encoding="utf-8"))
    diffs = []
    for r in base["rows"]:
        k = "%s/%s" % (r["sample_id"], r["sub_id"])
        if k not in cur: diffs.append((k, "MISSING")); continue
        if cur[k]["answer"] != r["answer"]: diffs.append((k, "ANSWER"))
        else:
            bc = sorted(r.get("citation_ids") or [])
            if cur[k]["cids"] != bc: diffs.append((k, "CIDS"))
    print()
    print("比对子问题数:", len(base["rows"]))
    print("不一致条数:", len(diffs))
    for d in diffs[:10]: print("  ", d)
    print("E-G18 =", "PASS" if not diffs else "FAIL")
    json.dump({"n": len(base["rows"]), "n_diff": len(diffs), "diffs": diffs[:20]},
              open("reports/phase-05/round21e-lead-equiv.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

if __name__ == "__main__": main()

