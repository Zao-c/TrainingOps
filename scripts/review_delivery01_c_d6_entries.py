"""Agent C · D6 补验：共享课件真实可命中 + 全部 task_version 入口矩阵。

覆盖所有接受 task_version_id 的入口：
  /api/rag/search   (合成语料, CourseRAGService)
  /api/rag/answer   (合成语料)
  /api/generate/pack(合成语料 + derive_allowed_task_versions)
  /api/materials    (工具层 search_lesson_materials -> 查 published_tasks)
  /api/lesson       (工具层 get_lesson_task -> 查 published_tasks)
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.app import V2Application, make_server
from src.persistence import make_engine, make_session_factory, init_db, seed_synthetic_p01
from src.persistence.models import PublishedTaskRow
from src.persistence.seed import SAMPLE_SHARED_DOC_ID

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB_PROD = os.path.join(ROOT, "assets", "real", "library.db")
TOK = {"C1": "demo-student-a", "C2": "demo-student-b", "T1": "demo-teacher-1"}


def call(base, path, token, method="GET", body=None):
    req = urllib.request.Request(base + path, method=method,
                                 headers={"X-Session-Token": token,
                                          "Content-Type": "application/json"},
                                 data=(json.dumps(body).encode() if body else None))
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return {"status": resp.status, "body": json.loads(resp.read().decode("utf-8", "replace"))}
    except urllib.error.HTTPError as exc:
        try:
            b = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            b = {}
        return {"status": exc.code, "body": b}
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "error": type(exc).__name__ + ": " + str(exc)}


def q(s):
    return urllib.parse.quote(s)


def main():
    os.makedirs(EVID, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="d6b-")
    lib_copy = os.path.join(tmp, "lib.db")
    out = {}
    try:
        shutil.copy2(LIB_PROD, lib_copy)
        os.environ["V2_LIBRARY_DB"] = lib_copy

        # 场景：C2 无已发布任务（生产现状）
        core = os.path.join(tmp, "core.db")
        eng = make_engine("sqlite:///" + core.replace("\\", "/"))
        init_db(eng, seed_synthetic_p01)

        app = V2Application(core, os.path.join(tmp, "ckpt.db"),
                            os.path.join(tmp, "trace.jsonl"), rag_source="library")
        srv = make_server(app, "127.0.0.1", 0)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            tvs = ["TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-NOT-EXIST"]
            matrix = {}
            for who in ("C1", "C2"):
                for tv in tvs:
                    e = {}
                    r = call(base, "/api/rag/search?q=%s&task_version_id=%s" % (q("轨迹规划"), q(tv)), TOK[who])
                    e["rag_search"] = r["status"]
                    r = call(base, "/api/rag/answer?q=%s&task_version_id=%s" % (q("工件坐标系"), q(tv)), TOK[who])
                    e["rag_answer"] = r["status"]
                    r = call(base, "/api/generate/pack?task_version_id=%s" % q(tv), TOK[who])
                    e["generate_pack"] = r["status"]
                    e["generate_pack_fail"] = (r.get("body") or {}).get("fail_code")
                    matrix["%s|%s" % (who, tv)] = e
            out["task_version_entry_matrix"] = matrix

            # 工具层：/api/materials 只接受默认 task_version（来自会话）
            out["materials"] = {
                "C1": {"status": call(base, "/api/materials", TOK["C1"])["status"]},
                "C2": {"status": call(base, "/api/materials", TOK["C2"])["status"]},
            }
            out["lesson"] = {
                "C1": {"status": call(base, "/api/lesson", TOK["C1"])["status"]},
                "C2": {"status": call(base, "/api/lesson", TOK["C2"])["status"]},
            }

            # 共享课件可命中：C1 用 ELEC 相关词，C2 用 ROB-OP 相关词
            shared = {}
            for who, query in (("C1", "电子技术"), ("C2", "电子技术"),
                               ("C1", "讲稿"), ("C2", "讲稿")):
                r = call(base, "/api/rag/library?q=%s&limit=20" % q(query), TOK[who])
                chunks = ((r.get("body") or {}).get("result") or {}).get("chunks") or []
                ids = sorted({c.get("doc_id") for c in chunks})
                shared["%s|%s" % (who, query)] = {
                    "status": r["status"], "n": len(chunks),
                    "shared_hit": SAMPLE_SHARED_DOC_ID in ids,
                    "doc_ids": ids[:8],
                }
            out["shared_doc_hits"] = shared
            out["shared_doc_id"] = SAMPLE_SHARED_DOC_ID

            # 跨班：C2 是否能看到 C1 独有课程（ELEC / PLAN-918 / RAG-V1 / ROB-OFL）
            leak = {}
            for who, query in (("C2", "918制教学计划"), ("C2", "电子技术 教案"),
                               ("C1", "工业机器人操作与编程")):
                r = call(base, "/api/rag/library?q=%s&limit=20" % q(query), TOK[who])
                chunks = ((r.get("body") or {}).get("result") or {}).get("chunks") or []
                leak["%s|%s" % (who, query)] = {
                    "status": r["status"], "n": len(chunks),
                    "course_codes": sorted({c.get("course_code") for c in chunks if c.get("course_code")}),
                }
            out["cross_class_probe"] = leak

            with open(os.path.join(EVID, "d6-entry-matrix.json"), "w", encoding="utf-8") as fh:
                json.dump(out, fh, ensure_ascii=False, indent=2)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
