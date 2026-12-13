"""Agent C · 伪造身份 / 伪造 task_version 攻击面（真实 HTTP，隔离库）。"""
from __future__ import annotations
import json, os, shutil, sys, tempfile, threading, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.persistence import make_engine, init_db, seed_synthetic_p01
from src.persistence.models import PublishedTaskRow
from src.persistence import make_session_factory

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")

FORGERY = [
    {"user_id": "U-SYN-B"},
    {"role": "teacher"},
    {"class_scope_ids": ["C2-SYN"]},
    {"tenant_id": "TEN-X"},
    {"trace_id": "TRC-FAKE"},
    {"request_id": "REQ-FAKE"},
    {"user_id": "U-SYN-B", "role": "teacher", "class_scope_ids": ["C1-SYN", "C2-SYN"]},
]

def post(base, path, token, body):
    data = json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method="POST",
        headers={"X-Session-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return {"status": r.status, "body": json.loads(r.read().decode())}
    except urllib.error.HTTPError as e:
        try: b = json.loads(e.read().decode())
        except Exception: b = {}
        return {"status": e.code, "body": b}
    except Exception as e:
        return {"status": None, "error": str(e)}

def get(base, path, token):
    req = urllib.request.Request(base + path, headers={"X-Session-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return {"status": r.status, "body": json.loads(r.read().decode())}
    except urllib.error.HTTPError as e:
        try: b = json.loads(e.read().decode())
        except Exception: b = {}
        return {"status": e.code, "body": b}
    except Exception as e:
        return {"status": None, "error": str(e)}

tmp = tempfile.mkdtemp(prefix="forgery-")
lib_copy = os.path.join(tmp, "lib.db")
shutil.copy2(LIB, lib_copy)
os.environ["V2_LIBRARY_DB"] = lib_copy
core = os.path.join(tmp, "core.db")
eng = make_engine("sqlite:///" + core.replace("\\", "/"))
init_db(eng, seed_synthetic_p01)
with make_session_factory(eng)() as s:
    s.add(PublishedTaskRow(task_version_id="TV-SYN-OTHER-CLASS",
        published_task_id="PT-SYN-OTHER", class_id="C2-SYN", goal="C2",
        steps_json="[]", material_refs_json="[]", version=1)); s.commit()
app = V2Application(core, os.path.join(tmp, "c.db"), os.path.join(tmp, "t.jsonl"), rag_source="library")
srv = make_server(app, "127.0.0.1", 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]
out = {"note": "隔离库；生产库只读"}
try:
    # 1) 身份字段伪造（请求体）
    out["identity_forgery"] = []
    for payload in FORGERY:
        body = dict(payload)
        body["text"] = "今天要做什么"
        r = post(base, "/api/agent/turn", "demo-student-a", body)
        out["identity_forgery"].append({
            "injected": sorted(payload.keys()),
            "status": r["status"],
            "fail_code": (r.get("body") or {}).get("fail_code"),
        })
    # 2) 未知 token
    out["bad_token"] = get(base, "/api/lesson", "demo-student-zzz")
    out["no_token"] = get(base, "/api/lesson", "")
    # 3) 学生调用教师端点
    out["student_teacher_endpoint"] = get(base, "/api/teacher/difficulties?class_id=C1-SYN", "demo-student-a")
    # 4) 教师访问非管辖班
    out["teacher_other_class"] = get(base, "/api/teacher/difficulties?class_id=C2-SYN", "demo-teacher-1")
    # 5) 学生调用教师核验写
    out["student_verify_write"] = post(base, "/api/teacher/verify_difficulty", "demo-student-a",
        {"record_id": "DR-X", "verdict": "teacher_verified", "class_id": "C1-SYN", "operation_id": "OP-X"})
    # 6) 跨班任务版本（真实 HTTP）
    for who, tok in (("C1", "demo-student-a"), ("C2", "demo-student-b")):
        for tv in ("TV-SYN-001", "TV-SYN-OTHER-CLASS"):
            r = get(base, "/api/rag/search?q=%E8%BD%A8%E8%BF%B9&task_version_id=" + tv, tok)
            out["rag_search_%s_%s" % (who, tv)] = {"status": r["status"],
                "fail": (r.get("body") or {}).get("fail_code")}
    with open(os.path.join(EVID, "forgery-attack.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    print(json.dumps(out, ensure_ascii=False, indent=2))
finally:
    srv.shutdown(); shutil.rmtree(tmp, ignore_errors=True)
