"""D6 精证：/api/rag/answer 对未发布 task_version 的正文与引用。"""
import json, os, shutil, sys, tempfile, threading, urllib.error, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.persistence import make_engine, init_db, seed_synthetic_p01

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")

def call(base, path, token):
    req = urllib.request.Request(base + path, headers={"X-Session-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return {"status": r.status, "body": json.loads(r.read().decode("utf-8", "replace"))}
    except urllib.error.HTTPError as e:
        try: b = json.loads(e.read().decode("utf-8", "replace"))
        except Exception: b = {}
        return {"status": e.code, "body": b}

tmp = tempfile.mkdtemp(prefix="d6ans-")
lib_copy = os.path.join(tmp, "lib.db")
shutil.copy2(LIB, lib_copy)
os.environ["V2_LIBRARY_DB"] = lib_copy
core = os.path.join(tmp, "core.db")
init_db(make_engine("sqlite:///" + core.replace("\\", "/")), seed_synthetic_p01)
app = V2Application(core, os.path.join(tmp, "c.db"), os.path.join(tmp, "t.jsonl"), rag_source="library")
srv = make_server(app, "127.0.0.1", 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]

out = {"note": "C2 无 published_tasks 行（生产现状）；生产库只读，实验在副本上"}
try:
    for who, tok in (("C1", "demo-student-a"), ("C2", "demo-student-b")):
        for tv in ("TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-NOT-EXIST"):
            r = call(base, "/api/rag/answer?q=%s&task_version_id=%s" % (
                urllib.parse.quote("工件坐标系如何标定"), urllib.parse.quote(tv)), tok)
            b = r["body"]
            out["%s|%s" % (who, tv)] = {
                "http_status": r["status"],
                "answer": b.get("answer"),
                "cites_unpublished_chunks": any(
                    x in str(b.get("answer") or "")
                    for x in ("CH-SYN-OTH-001", "CH-SYN-OTH-002", "CH-SYN-OTH-003")),
                "refused": "无已授权依据" in str(b.get("answer") or ""),
            }
    with open(os.path.join(EVID, "d6-answer-bodies.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    print(json.dumps(out, ensure_ascii=False, indent=2))
finally:
    srv.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)
