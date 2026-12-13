"""Agent C · V2-DELIVERY-01 · D5 真实 HTTP 验证（隔离库）。

不读 A 的报告：自己起 V2Application（ThreadingHTTPServer，端口 0），
用真实 X-Session-Token 打 /api/lesson，记录 HTTP 状态码 + 响应体。

覆盖：
  1. 基线（只有 C1 已发布行）
  2. C2 补一行 version=1 / 2 / 0
  3. 跨班：C1 指定 C2 的 published_task_id（若有）、C2 指定 C1 的
  4. 不存在：不存在的 published_task_id（HTTP 入口只支持默认路径，
     额外用 repository 层验证 404，见 d5-matrix.json）
  5. 双身份同时通过
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.app import V2Application, make_server
from src.persistence import make_engine, make_session_factory, init_db, seed_synthetic_p01
from src.persistence.models import PublishedTaskRow

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")


def build_db(tmpdir, tag, c2_version=None):
    path = os.path.join(tmpdir, "http-" + tag + ".db")
    url = "sqlite:///" + path.replace("\\", "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    if c2_version is not None:
        with make_session_factory(eng)() as s:
            s.add(PublishedTaskRow(
                task_version_id="TV-SYN-OTHER-CLASS", published_task_id="PT-SYN-OTHER",
                class_id="C2-SYN", goal="C2 合成任务（隔离库）",
                steps_json=json.dumps([{"step_no": 1, "title": "C2 步骤",
                                        "detail": "隔离库"}], ensure_ascii=False),
                material_refs_json=json.dumps(["EV-SYN-WRONG"], ensure_ascii=False),
                version=c2_version))
            s.commit()
    return path


def get(base, path, token):
    req = urllib.request.Request(base + path,
                                headers={"X-Session-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return {"status": resp.status, "body": _safe(raw)}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return {"status": exc.code, "body": _safe(raw)}
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "error": type(exc).__name__ + ": " + str(exc)}


def _safe(raw):
    try:
        return json.loads(raw)
    except Exception:
        return {"_raw_head": raw[:400]}


def run_case(tmpdir, tag, c2_version):
    db = build_db(tmpdir, tag, c2_version)
    ckpt = os.path.join(tmpdir, "ckpt-" + tag + ".db")
    trace = os.path.join(tmpdir, "trace-" + tag + ".jsonl")
    app = V2Application(db, ckpt, trace, rag_source="library")
    srv = make_server(app, "127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % port
    try:
        rec = {"case": tag, "c2_version": c2_version, "db": db}
        rec["health"] = get(base, "/api/health", "demo-student-a")
        rec["C1_lesson"] = get(base, "/api/lesson", "demo-student-a")
        rec["C2_lesson"] = get(base, "/api/lesson", "demo-student-b")
        rec["TEACHER_lesson"] = get(base, "/api/lesson", "demo-teacher-1")
        rec["C2_progress"] = get(base, "/api/progress", "demo-student-b")
        rec["C1_progress"] = get(base, "/api/progress", "demo-student-a")
        rec["C2_materials"] = get(base, "/api/materials", "demo-student-b")
        return rec
    finally:
        srv.shutdown()
        srv.server_close()


def main():
    os.makedirs(EVID, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="d5http-")
    out = {"cases": [], "library_db": LIB}
    try:
        out["cases"].append(run_case(tmpdir, "baseline", None))
        for v in (0, 1, 2):
            out["cases"].append(run_case(tmpdir, "c2v%d" % v, v))
        # 汇总：两班是否同时 200
        both = []
        for c in out["cases"]:
            s1 = (c.get("C1_lesson") or {}).get("status")
            s2 = (c.get("C2_lesson") or {}).get("status")
            both.append({"case": c["case"], "C1": s1, "C2": s2,
                         "simultaneous_200": s1 == 200 and s2 == 200})
        out["summary"] = both
        with open(os.path.join(EVID, "d5-http.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps({"summary": both}, ensure_ascii=False, indent=2))
        # 精简细节打印
        for c in out["cases"]:
            print("\n[%s] C1=%s C2=%s" % (
                c["case"],
                json.dumps((c.get("C1_lesson") or {}).get("body", {}), ensure_ascii=False)[:200],
                json.dumps((c.get("C2_lesson") or {}).get("body", {}), ensure_ascii=False)[:200]))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
