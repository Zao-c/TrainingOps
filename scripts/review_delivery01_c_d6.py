"""Agent C · V2-DELIVERY-01 · D6 独立审查（真实 HTTP + 隔离库副本）。

不读 A/B 的报告。自己：
  1. 复制 assets/real/library.db 到临时目录（绝不写生产库）
  2. 起真实 V2Application（ThreadingHTTPServer, port 0）
  3. 用真实 X-Session-Token 打全部相关入口

核心问题（D6）：未发布 task_version 是否在所有入口都被拒绝？
以及 RAG 路径与工具路径的授权口径是否同源。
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
LIB_PROD = os.path.join(ROOT, "assets", "real", "library.db")

TOKENS = {"C1": "demo-student-a", "C2": "demo-student-b",
          "T1": "demo-teacher-1", "ADMIN": "demo-admin-1"}


def build_core(tmpdir, tag, c2_version=None):
    path = os.path.join(tmpdir, "core-" + tag + ".db")
    eng = make_engine("sqlite:///" + path.replace("\\", "/"))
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


def call(base, path, token, method="GET", body=None):
    url = base + path
    data = None
    headers = {"X-Session-Token": token}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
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
        return {"_raw_head": raw[:300]}


def brief(res, keys=("ok", "fail_code", "answer", "result", "count")):
    b = res.get("body") or {}
    out = {"status": res.get("status")}
    if isinstance(b, dict):
        for k in keys:
            if k in b:
                v = b[k]
                s = json.dumps(v, ensure_ascii=False)
                out[k] = s[:220]
    if res.get("error"):
        out["error"] = res["error"]
    return out


def main():
    os.makedirs(EVID, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="d6review-")
    lib_copy = os.path.join(tmpdir, "library-copy.db")
    out = {"library_prod": LIB_PROD, "library_copy": lib_copy,
           "note": "生产库只读；实验全部在副本上"}
    try:
        print("[1/3] 复制真实库副本 ...", flush=True)
        shutil.copy2(LIB_PROD, lib_copy)
        os.environ["V2_LIBRARY_DB"] = lib_copy

        # 场景 A：C2 无已发布任务（生产现状）
        print("[2/3] 场景 A：C2 无 published_tasks 行 ...", flush=True)
        core_a = build_core(tmpdir, "noC2", None)
        cases_a = run_server(core_a, tmpdir, "A")
        out["caseA_c2_unpublished"] = cases_a

        # 场景 B：C2 有合法已发布任务
        print("[3/3] 场景 B：C2 有已发布任务 ...", flush=True)
        core_b = build_core(tmpdir, "withC2", 1)
        cases_b = run_server(core_b, tmpdir, "B")
        out["caseB_c2_published"] = cases_b

        # 核心判定：未发布 task_version 在各入口的授权口径
        out["verdicts"] = analyse(out)

        with open(os.path.join(EVID, "d6-entries.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps(out["verdicts"], ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


def run_server(core_db, tmpdir, tag):
    ckpt = os.path.join(tmpdir, "ckpt-" + tag + ".db")
    trace = os.path.join(tmpdir, "trace-" + tag + ".jsonl")
    app = V2Application(core_db, ckpt, trace, rag_source="library")
    srv = make_server(app, "127.0.0.1", 0)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = "http://127.0.0.1:%d" % port
    res = {}
    try:
        res["health"] = brief(call(base, "/api/health", TOKENS["C1"]),
                              ("ok", "rag_source", "rag_library_available",
                               "authz_provisioned", "authz_contract_version"))
        # 1) 合成语料 RAG 调试端点（D6 的主战场）
        for who in ("C1", "C2"):
            for tv in ("TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-NOT-EXIST",
                       "TV-SYN-C2-001"):
                key = "rag_search_%s_%s" % (who, tv)
                res[key] = brief(call(
                    base, "/api/rag/search?q=%E8%BD%A8%E8%BF%B9%E8%A7%84%E5%88%92&task_version_id=" + tv,
                    TOKENS[who]))
                key2 = "rag_answer_%s_%s" % (who, tv)
                res[key2] = brief(call(
                    base, "/api/rag/answer?q=%E5%B7%A5%E4%BB%B6%E5%9D%90%E6%A0%87%E7%B3%BB&task_version_id=" + tv,
                    TOKENS[who]))
        # 2) 工具层：/api/materials（search_lesson_materials，查 published_tasks）
        for who in ("C1", "C2"):
            res["materials_%s" % who] = brief(call(base, "/api/materials", TOKENS[who]))
        # 3) 真实库 RAG：/api/rag/library
        for who in ("C1", "C2"):
            res["rag_library_%s" % who] = brief(call(
                base, "/api/rag/library?q=%E7%A4%BA%E6%95%99%E5%99%A8&top_k=3", TOKENS[who]))
        # 4) 真实库检索：/api/library/search
        for who in ("C1", "C2"):
            res["library_search_%s" % who] = brief(call(
                base, "/api/library/search?q=%E7%A4%BA%E6%95%99%E5%99%A8", TOKENS[who]),
                ("ok", "count", "documents", "hits", "fail_code"))
        # 5) 共享课件可回查：按 doc_id 查 asset/documents
        res["library_documents_shared"] = brief(call(
            base, "/api/library/documents?doc_id=doc_df530d4ea4f229c3", TOKENS["C2"]),
            ("ok", "count", "documents", "fail_code"))
        res["library_documents_shared_C1"] = brief(call(
            base, "/api/library/documents?doc_id=doc_df530d4ea4f229c3", TOKENS["C1"]),
            ("ok", "count", "documents", "fail_code"))
        # 6) 引用回查：伪造 / 越权 / 合法
        for who in ("C1", "C2"):
            res["rag_verify_%s" % who] = brief(call(
                base, "/api/rag/verify", TOKENS[who], "POST",
                {"citation_ids": ["CH-SYN-001", "CH-SYN-OTH-001", "NO-SUCH-ID"]}),
                ("ok", "result", "fail_code"))
        # 7) 跨班：C1 用 C2 的 task_version 访问真实库
        res["library_search_C1_scope"] = brief(call(
            base, "/api/library/stats", TOKENS["C1"]), ("ok", "fail_code", "count"))
        res["library_search_C2_scope"] = brief(call(
            base, "/api/library/stats", TOKENS["C2"]), ("ok", "fail_code", "count"))
    finally:
        srv.shutdown()
        srv.server_close()
    return res


def analyse(out):
    """核心判定：同一「未发布 task_version」在两条路径上的授权口径是否同源。"""
    v = {}
    for case_key in ("caseA_c2_unpublished", "caseB_c2_published"):
        c = out.get(case_key) or {}
        v[case_key] = {
            "C2_rag_search_TV-SYN-OTHER-CLASS": c.get("rag_search_C2_TV-SYN-OTHER-CLASS"),
            "C2_rag_answer_TV-SYN-OTHER-CLASS": c.get("rag_answer_C2_TV-SYN-OTHER-CLASS"),
            "C2_materials_tool": c.get("materials_C2"),
            "C2_rag_search_TV-NOT-EXIST": c.get("rag_search_C2_TV-NOT-EXIST"),
            "C1_rag_search_TV-SYN-OTHER-CLASS": c.get("rag_search_C1_TV-SYN-OTHER-CLASS"),
        }
    # 明确判定：合成 RAG 端点是否对「published_tasks 中不存在」的 id 放行
    a = out.get("caseA_c2_unpublished") or {}
    s_other = (a.get("rag_search_C2_TV-SYN-OTHER-CLASS") or {}).get("status")
    s_notexist = (a.get("rag_search_C2_TV-NOT-EXIST") or {}).get("status")
    tool_c2 = (a.get("materials_C2") or {})
    v["D6_core_finding"] = {
        "未发布TV-SYN-OTHER-CLASS_C2_rag_search_http": s_other,
        "完全不存在TV-NOT-EXIST_C2_rag_search_http": s_notexist,
        "工具层C2_/api/materials": tool_c2,
        "口径是否同源": (s_other == 200 and tool_c2.get("status") != 200),
    }
    return v


if __name__ == "__main__":
    raise SystemExit(main())
