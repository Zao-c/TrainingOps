"""调试：/api/rag/library 为什么 0 命中。"""
import json, os, shutil, sys, tempfile, threading, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.persistence import make_engine, init_db, seed_synthetic_p01

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "assets", "real", "library.db")
tmp = tempfile.mkdtemp(prefix="dbg-")
lib_copy = os.path.join(tmp, "lib.db")
shutil.copy2(LIB, lib_copy)
os.environ["V2_LIBRARY_DB"] = lib_copy
core = os.path.join(tmp, "core.db")
init_db(make_engine("sqlite:///" + core.replace("\\", "/")), seed_synthetic_p01)
app = V2Application(core, os.path.join(tmp, "c.db"), os.path.join(tmp, "t.jsonl"), rag_source="library")
print("app.library.db_path =", app.library.db_path)
print("library available =", app.library.available())
srv = make_server(app, "127.0.0.1", 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]
for who in ("demo-student-a", "demo-student-b"):
    for query in ("电子技术", "示教器", "轨迹规划"):
        url = base + "/api/rag/library?q=" + urllib.parse.quote(query) + "&limit=5"
        req = urllib.request.Request(url, headers={"X-Session-Token": who})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                b = json.loads(r.read().decode())
            print("\n=== %s | %s | status=%s" % (who, query, r.status))
            print("keys:", list(b.keys()))
            print("authz_scope:", json.dumps(b.get("authz_scope"), ensure_ascii=False)[:400])
            print("authz_enforced:", b.get("authz_enforced"))
            res = b.get("result") or {}
            print("count:", res.get("count"), "n_chunks:", len(res.get("chunks") or []))
            print("note:", str(b.get("note"))[:120])
        except Exception as e:
            print("ERR", who, query, type(e).__name__, e)
# 直接调用对比
from src.library.search import Library
lib = Library(lib_copy)
hits = lib.search_contexts("电子技术", limit=5, safe_only=True)
print("\nDIRECT search_contexts (no scope):", len(hits), [h.doc_id for h in hits])
srv.shutdown()
