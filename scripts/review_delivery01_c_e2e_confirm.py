"""E2E 步骤 7-8 精确复现：提案 → interrupt → 确认 → 写入。

记录每一步的完整响应，定位"确认后未写入"的真实原因。
"""
from __future__ import annotations
import json, os, shutil, sys, tempfile, threading, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.persistence import make_engine, init_db, seed_synthetic_p01

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")


def post(base, path, token, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
        method="POST", headers={"X-Session-Token": token,
                                "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return {"status": r.status, "body": json.loads(r.read().decode())}
    except urllib.error.HTTPError as e:
        try: b = json.loads(e.read().decode())
        except Exception: b = {}
        return {"status": e.code, "body": b}
    except Exception as e:
        return {"status": None, "error": str(e)}


def counts(core):
    import sqlite3
    con = sqlite3.connect(core)
    try:
        return {t: con.execute("select count(*) from " + t).fetchone()[0]
                for t in ("difficulty_records", "audit_records")}
    finally:
        con.close()


def main():
    tmp = tempfile.mkdtemp(prefix="e2e78-")
    lib = os.path.join(tmp, "lib.db")
    shutil.copy2(LIB, lib)
    os.environ["V2_LIBRARY_DB"] = lib
    core = os.path.join(tmp, "core.db")
    init_db(make_engine("sqlite:///" + core.replace("\\", "/")), seed_synthetic_p01)
    app = V2Application(core, os.path.join(tmp, "c.db"), os.path.join(tmp, "t.jsonl"),
                        rag_source="library")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    out = {"base": base, "db_before": counts(core), "turns": []}
    try:
        tid = "TH-E2E-78"
        # turn 1: 提案
        r1 = post(base, "/api/agent/turn", "demo-student-a",
                  {"message": "第二步我还是不会，帮我记一下", "thread_id": tid})
        b1 = r1["body"]
        out["turns"].append({"turn": 1, "status": r1["status"],
            "intent": b1.get("intent"), "interrupt_value": b1.get("interrupt_value"),
            "proposal_id": b1.get("proposal_id"), "operation_id": b1.get("operation_id"),
            "next": b1.get("next"), "confirm_action": b1.get("confirm_action"),
            "answer": b1.get("answer"), "mode": b1.get("mode"),
            "db": counts(core)})
        # turn 2: 确认
        r2 = post(base, "/api/agent/turn", "demo-student-a",
                  {"mode": "resume", "thread_id": tid, "confirm_action": "CONFIRM"})
        b2 = r2["body"]
        out["turns"].append({"turn": 2, "status": r2["status"],
            "intent": b2.get("intent"), "interrupt_value": b2.get("interrupt_value"),
            "created": b2.get("created"), "difficulty_count": b2.get("difficulty_count"),
            "audit_count": b2.get("audit_count"), "readback_found": b2.get("readback_found"),
            "operation_id": b2.get("operation_id"), "answer": b2.get("answer"),
            "mode": b2.get("mode"), "error_code": b2.get("error_code"),
            "failure_kind": b2.get("failure_kind"), "failure_reason": b2.get("failure_reason"),
            "db": counts(core)})
        out["db_after"] = counts(core)
        with open(os.path.join(EVID, "e2e-proposal-confirm.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        srv.shutdown(); shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
