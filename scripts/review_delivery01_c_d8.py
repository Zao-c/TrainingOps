"""Agent C · D8 量化：合成语料调试端点的生产可达性与内容边界。

Lead 裁决 1 要求量化三件事：
  (a) /api/rag/search 对任意身份、任意 task_version 是否都能拿到 CH-SYN-* 合成片段？
  (b) 这些合成片段是否可能泄露真实课程内容？
  (c) 处置建议。

另附 Lead 裁决 2 的独立验证：
  共享文档 doc_df530d4ea4f229c3 在两班、各种 task_version 下的可见性。
"""
from __future__ import annotations
import json, os, shutil, sys, tempfile, threading, urllib.error, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.persistence import make_engine, init_db, seed_synthetic_p01

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")
TOKENS = {"C1": "demo-student-a", "C2": "demo-student-b",
          "T1": "demo-teacher-1", "ADMIN": "demo-admin-1"}
TVS = ["TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-SYN-C2-001", "TV-NOT-EXIST", "", "../etc/passwd"]


def call(base, path, token):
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


def main():
    os.makedirs(EVID, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="d8-")
    lib_copy = os.path.join(tmp, "lib.db")
    shutil.copy2(LIB, lib_copy)
    os.environ["V2_LIBRARY_DB"] = lib_copy
    core = os.path.join(tmp, "core.db")
    init_db(make_engine("sqlite:///" + core.replace("\\", "/")), seed_synthetic_p01)
    app = V2Application(core, os.path.join(tmp, "c.db"), os.path.join(tmp, "t.jsonl"),
                        rag_source="library")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    out = {"note": "隔离库副本；生产库只读", "base": base}
    try:
        # ---------- (a) 身份 × task_version 矩阵 ----------
        matrix = {}
        for who, tok in TOKENS.items():
            for tv in TVS:
                url = "/api/rag/search?q=%s&task_version_id=%s" % (
                    urllib.parse.quote("轨迹规划 碰撞检测"), urllib.parse.quote(tv))
                r = call(base, url, tok)
                b = r.get("body") or {}
                res = (b.get("result") or {})
                cits = res.get("citations") or []
                matrix["%s|%s" % (who, tv or "<empty>")] = {
                    "http": r["status"],
                    "ok": b.get("ok"),
                    "fail_code": b.get("fail_code"),
                    "resolved": res.get("resolved"),
                    "n_citations": len(cits),
                    "chunk_ids": [c.get("chunk_id") for c in cits][:5],
                }
        out["a_matrix"] = matrix

        # 汇总：谁能拿到 CH-SYN-*
        reach = {}
        for k, v in matrix.items():
            if v.get("chunk_ids"):
                reach[k] = v["chunk_ids"]
        out["a_who_gets_synthetic_chunks"] = reach

        # ---------- (b) 合成片段是否泄露真实内容 ----------
        from src.rag.seed import SYN_CORPUS
        import sqlite3
        con = sqlite3.connect("file:" + lib_copy + "?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            real_doc_ids = {r["doc_id"] for r in con.execute("select doc_id from documents")}
            real_texts = [r["body_text"] for r in con.execute(
                "select body_text from contexts limit 3000") if r["body_text"]]
        finally:
            con.close()
        # 合成片段的文本是否出现在真实课件文本里
        leak = []
        for ch in SYN_CORPUS:
            t = (ch.text or "").strip()
            if not t:
                continue
            probe = t[:24]
            hit = any(probe in rt for rt in real_texts) if probe else False
            leak.append({"chunk_id": ch.chunk_id,
                         "synthetic_doc_locator": ch.locator,
                         "chunk_id_in_real_docs": ch.chunk_id in real_doc_ids,
                         "text_prefix_found_in_real_contexts": hit})
        out["b_synthetic_vs_real"] = {
            "n_chunks": len(SYN_CORPUS),
            "any_chunk_id_collides_with_real_doc_id": any(x["chunk_id_in_real_docs"] for x in leak),
            "any_text_prefix_found_in_real_contexts": any(
                x["text_prefix_found_in_real_contexts"] for x in leak),
            "detail": leak,
            "synthetic_course_code": "ROB-OLP-SYN（合成，真实库不存在）",
        }

        # ---------- (c) 端点是否默认可达 ----------
        out["c_reachability"] = {
            "/api/rag/search": call(base, "/api/rag/search?q=x&task_version_id=TV-SYN-001",
                                    TOKENS["C1"])["status"],
            "/api/rag/answer": call(base, "/api/rag/answer?q=x&task_version_id=TV-SYN-001",
                                    TOKENS["C1"])["status"],
            "/api/rag/verify": call(base, "/api/rag/verify", TOKENS["C1"])["status"],
            "health_exposes_dev_flag": None,
        }
        h = (call(base, "/api/health", TOKENS["C1"]).get("body") or {})
        out["c_reachability"]["health_exposes_dev_flag"] = any(
            k in h for k in ("rag_debug_endpoints", "rag_synthetic_endpoint", "dev_only"))

        # ---------- Lead 裁决 2：共享文档可见性 ----------
        shared = "doc_df530d4ea4f229c3"
        shared_matrix = {}
        for who in ("C1", "C2"):
            for tv in ["TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-SYN-C2-001", ""]:
                url = "/api/rag/library?q=%s&limit=20" % urllib.parse.quote("电子技术 讲稿")
                r = call(base, url, TOKENS[who])
                b = r.get("body") or {}
                chunks = (b.get("result") or {}).get("chunks") or b.get("chunks") or []
                ids = sorted({c.get("doc_id") for c in chunks})
                shared_matrix["%s|%s" % (who, tv or "<none>")] = {
                    "http": r["status"],
                    "n": len(chunks),
                    "shared_visible": shared in ids,
                    "doc_ids": ids[:6],
                    "fail_code": b.get("fail_code"),
                }
        out["shared_doc_visibility"] = {
            "shared_doc_id": shared,
            "note": "本端点 /api/rag/library 不接 task_version_id（课程知识问答路径）",
            "matrix": shared_matrix,
        }

        with open(os.path.join(EVID, "d8-debug-endpoints.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps({k: out[k] for k in
                          ("a_who_gets_synthetic_chunks", "b_synthetic_vs_real",
                           "c_reachability", "shared_doc_visibility")},
                         ensure_ascii=False, indent=2)[:7000])
    finally:
        srv.shutdown(); shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
