"""定位 /api/rag/library 0 命中的真实原因（monkeypatch 拦截）。"""
import json, os, shutil, sys, tempfile, threading, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.persistence import make_engine, init_db, seed_synthetic_p01
import src.library.search as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "assets", "real", "library.db")
tmp = tempfile.mkdtemp(prefix="dbg2-")
lib_copy = os.path.join(tmp, "lib.db")
shutil.copy2(LIB, lib_copy)
os.environ["V2_LIBRARY_DB"] = lib_copy

_orig = S.Library.search_contexts
def traced(self, query, **kw):
    ms = kw.get("material_scope")
    frag = S.scope_conditions(ms, "d")
    print("\n[CALL] query=%r limit=%r safe_only=%r" % (query, kw.get("limit"), kw.get("safe_only")))
    print("       scope frag=%r params=%r" % (frag[0][:120], frag[1]))
    print("       db_path=%r" % self.db_path)
    from src.library.search import _fts_query
    print("       fts expr=%r" % (_fts_query(query)[0],))
    out = _orig(self, query, **kw)
    print("       -> hits=%d %r" % (len(out), [h.doc_id for h in out][:5]))
    return out
S.Library.search_contexts = traced

core = os.path.join(tmp, "core.db")
init_db(make_engine("sqlite:///" + core.replace("\\", "/")), seed_synthetic_p01)
app = V2Application(core, os.path.join(tmp, "c.db"), os.path.join(tmp, "t.jsonl"), rag_source="library")
srv = make_server(app, "127.0.0.1", 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]
url = base + "/api/rag/library?q=" + urllib.parse.quote("电子技术") + "&limit=5"
req = urllib.request.Request(url, headers={"X-Session-Token": "demo-student-a"})
with urllib.request.urlopen(req, timeout=60) as r:
    b = json.loads(r.read().decode())
print("\nHTTP chunks:", len(b["result"]["chunks"]))

# 直接调用同一实现
from src.authz.scope import MaterialScope
ms = MaterialScope(class_ids=("C1-SYN",), course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"),
                   doc_ids=(), shared_doc_ids=("doc_df530d4ea4f229c3","doc_public_sample_001"))
lib = S.Library(lib_copy)
print("\n[DIRECT] hits:", len(lib.search_contexts("电子技术", limit=5, safe_only=True, material_scope=ms)))
srv.shutdown()
