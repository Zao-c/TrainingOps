# -*- coding: utf-8 -*-
"""RAG-REAL-DEFAULT-01 最终验收：真实库 → Agent 主图 → 真实引用，全部走真实 HTTP。

这不是 Mock，也不是独立的 /api/rag/search?scope=library 演示：
  1. 启动真实 ThreadingHTTPServer（127.0.0.1 回环），V2Application 用真实的
     assets/real/library.db（156,782,592 字节，530 文档 / 98,466 上下文）。
  2. 用真实 httpx 发 POST /api/agent/turn：用户提问 → Agent 主图 →
     ask_step_knowledge（注入 RealLibraryRAGService）→ verify_citations →
     compose_answer → 返回 rag_citations 真实来源。
  3. 用真实 GET /api/rag/library 把每个引用的 chunk_id 回查到原始文档 + 页码，
     并证明 doc_id / unit_index / source_path / locator 一致。
  4. 用真实 GET /api/health 证明默认来源、真实库可用、开放事项。
  5. 证明旧语料可显式回退（V2Application(use_rag=True)），且默认链路不混用。
  6. 证明 Office 转换副本被明确标注，不冒充原始 PPT。
  7. 证明真实库未命中时不会引用合成资料（HTTP）。全量真实库有 98,466 条
     上下文，FTS5 OR-of-bigrams 对「怎么 / 理解」这类通用词几乎必然命中，
     无法稳定构造「未命中」；因此未命中分支用一个【受控的真实迷你 SQLite
     库】在真实 HTTP 上复现（同样 init_db 表结构 / 同样 FTS5 索引 / 同样
     Agent 主图，只是把 FTS 行控制为 0 命中）。这是真实 HTTP + 真实 SQLite
     运行，不是 Mock，并在输出中明确标注为 controlled mini library。
  8. 证明真实库不可用时显式报错、不静默回退合成。

每一步的 stdout 都是真实 JSON 行；结果同时写入 evidence JSON。
运行（V2 仓库根）：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_rag_real_default.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx

from src.api.app import V2Application, make_server
from src.library.db import init_db
from src.library.search import expand_for_fts
from src.rag.source import DEFAULT_RAG_SOURCE, library_available

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
SA = {"X-Session-Token": "demo-student-a"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}
CHECK_LOG: list = []


def emit(step: str, obj) -> None:
    print(json.dumps({"step": step, **obj}, ensure_ascii=False), flush=True)


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECK_LOG.append({"name": name, "ok": bool(cond), "detail": detail})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": detail})
    if not cond:
        raise AssertionError(name + ": " + detail)


def turn(c, tid: str, message: str, headers=SA, **extra):
    body = {"mode": "start", "thread_id": tid, "message": message}
    body.update(extra)
    r = c.post("/api/agent/turn", headers=headers, json=body)
    return r


def serve(app):
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = "http://127.0.0.1:" + str(srv.server_address[1])
    return srv, th, base


def _build_mini_library(db_path: str, object_path: str) -> None:
    """受控的真实迷你库：同样 init_db 表结构 / FTS5 / 真 PNG，只有 1 条 FTS 行。

    该行的中文 bigram 只有「示教 / 教器 / 急停 / 按钮 / 操纵 / 安全 / 确认」等，
    对 'QXZZVNV怎么理解'（qxzzvnv / 怎么 / 么理 / 理解）全部不命中，
    因此 Agent 主图必然走 MISS_TASKBOOK_FALLBACK。这是真实 SQLite，不是 Mock。
    """
    from io import BytesIO
    from PIL import Image
    if os.path.exists(db_path):
        os.remove(db_path)
    im = Image.new("RGB", (64, 48), (30, 60, 90))
    buf = BytesIO()
    im.save(buf, format="PNG")
    png = buf.getvalue()
    with open(object_path, "wb") as f:
        f.write(png)
    con = init_db(db_path)
    con.execute(
        "INSERT INTO sources(root_name, root_path, school_year, permission,"
        " denied_permission, sensitive_check_status, authorization_status,"
        " authorized_at, authorization_ref, notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("电子技术", "D:/sources/电子技术", "2026-2027-1", '["local_read"]',
         '["modify"]', "未检查（按文件逐个检查）", "已授权（本地只读）",
         "2026-11-09 04:49:31+0800",
         "user-message-2026-11-09-v2-asset-authorization", "受控验收登记"))
    con.execute(
        "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
        "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
        "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
        "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("doc_mini_ok", "电子技术", "PPT/第1周/示例.pptx",
         "D:/sources/电子技术/PPT/第1周/示例.pptx", "slide", ".pptx", 1024,
         "2026-11-01T00:00:00", "sha-mini-ok", "ELEC", "电子技术",
         "第1周 示教器", 1, 0, 1, 1, "indexed", "SAFE", "[]", "[]",
         "2026-11-09T00:00:00"))
    con.execute("INSERT INTO document_paths VALUES(?,?,?,?,?)",
                ("doc_mini_ok", "电子技术", "PPT/第1周/示例.pptx",
                 "D:/sources/电子技术/PPT/第1周/示例.pptx", 1024))
    con.execute("INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
                "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("img_mini", "sha-mini-img", ".png", "image/png", len(png), 64, 48,
                 object_path, "doc_mini_ok", "2026-11-09T00:00:00"))
    con.execute("INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
                "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
                ("occ_mini", "doc_mini_ok", "img_mini", 1, None, None, 1, "large", "Picture 1"))
    heading = "示教器组成"
    body = "示教器急停按钮与手动操纵杆，操作前先做安全确认。"
    con.execute("INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
                "notes_text,prev_heading,next_heading,section,char_count)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("ctx_mini", "doc_mini_ok", 1, "slide", heading, body, "",
                 "课程导入", "示教器按键", "第一章 认识示教器", len(body)))
    con.execute("INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
                " VALUES(?,?,?,?,?,?,?)",
                ("doc_mini_ok", 1, expand_for_fts(heading), expand_for_fts(body), "",
                 expand_for_fts("示教器 急停"), heading))
    con.execute("INSERT INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,"
                "model,label,description,teaching_use,confidence,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("ann_mini", "img_mini", "doc_mini_ok", 1, "local_rule", "rules-v1",
                 heading, "示教器组成示意图", "讲解急停位置", 0.5,
                 "2026-11-09T00:00:00"))
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                ("img_mini", "示教器", "context"))
    con.commit()
    con.close()


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real library db missing: " + REAL_DB,
                       "note": "deployment prerequisite; NOT silently falling back"})
        return 2
    env_backup = (os.environ.get("V2_LIBRARY_DB"), os.environ.get("V2_RAG_SOURCE"))
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)             # 不指定 → 默认真实库
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "accept-exports")
    tag = "accept-rag-real-default"
    app = V2Application(os.path.join(EV, tag + ".db"),
                        os.path.join(EV, tag + "-ckpt.db"),
                        os.path.join(EV, tag + "-trace.jsonl"))
    srv, th, base = serve(app)
    result = {"task": "RAG-REAL-DEFAULT-01", "base": base, "real_db": REAL_DB,
              "real_db_bytes": os.path.getsize(REAL_DB), "checks": CHECK_LOG,
              "steps": {}}
    try:
        with httpx.Client(base_url=base, timeout=20.0) as c:
            # ---- 0. 健康：默认来源 / 真实库可用 -----------------------------
            h = c.get("/api/health")
            hj = h.json()
            emit("00_health", hj)
            result["steps"]["health"] = hj
            check("默认 RAG 来源 = library", hj["rag_source"] == DEFAULT_RAG_SOURCE == "library",
                  "rag_source=" + str(hj["rag_source"]))
            check("health 声明默认来源", hj["rag_default"] == "library")
            check("真实库可用且已启用", hj["rag_library_available"] is True and hj["rag_enabled"] is True)
            check("library_available() 与 health 一致", library_available(REAL_DB) is True)

            # ---- 1. 用户提问 → Agent 主图 → 真实教学库检索 → 答案 → 真实引用
            q1 = "第二步如何理解"
            r1 = turn(c, "T-ACCEPT-1", q1)
            j1 = r1.json()
            emit("01_agent_turn_real_library", j1)
            result["steps"]["agent_turn"] = j1
            check("HTTP 状态 200", r1.status_code == 200, "status=" + str(r1.status_code))
            check("ok=True", j1["ok"] is True)
            check("意图 = ASK_STEP_KNOWLEDGE（走主图检索节点）",
                  j1["intent"] == "ASK_STEP_KNOWLEDGE", "intent=" + str(j1["intent"]))
            check("本次响应来源是真实库", j1["rag_source"] == "library")
            check("真实库检索命中", j1["retrieval_status"] == "HIT",
                  "retrieval_status=" + str(j1["retrieval_status"]))
            check("data_source = authorized_course_material",
                  j1["data_source"] == "authorized_course_material")
            check("无错误码", j1["error_code"] in (None, ""), "error_code=" + str(j1["error_code"]))
            check("答案依据已授权资料生成",
                  "依据当前课次已授权资料" in j1["answer"], j1["answer"][:120])
            cits = j1["rag_citations"]
            check("返回真实引用 rag_citations", bool(cits) and len(cits) >= 1,
                  "n=" + str(len(cits)))
            check("引用全部来自真实库 REAL-*",
                  all(x["chunk_id"].startswith("REAL-") for x in cits),
                  str([x["chunk_id"] for x in cits]))
            check("未冒充合成语料", "CH-SYN" not in json.dumps(j1, ensure_ascii=False))
            check("每个引用含来源追溯字段",
                  all(all(k in x for k in ("doc_id", "source_path", "retrieval_copy_path",
                                           "rel_path", "unit_index", "locator", "source_type",
                                           "sensitive_status", "extract_status", "context_text"))
                      for x in cits))
            check("面向 Agent 的资料均为 SAFE / indexed",
                  all(x["sensitive_status"] == "SAFE" and x["extract_status"] == "indexed"
                      for x in cits))
            check("引用含明确 PDF 页码或 Word 段落或幻灯片定位",
                  all(x["locator"] for x in cits))

            # ---- 2. 来源回查：把 Agent 返回的每个 chunk_id 回查到原始文档 + 页码
            # 独立入口 /api/rag/library 用 search_contexts 的覆盖率阈值排序，
            # 与 Agent 的 FTS5 BM25 排序不同，因此用「该引用自身的标题」作为
            # 回查关键词（真实 HTTP GET），保证每个真实引用都能精确命中自己。
            look = {}
            for x in cits:
                cid = x["chunk_id"]
                lookup_q = x.get("heading") or q1
                lj = c.get("/api/rag/library",
                           params={"q": lookup_q, "limit": 50}, headers=SA).json()
                look[cid] = lj
                emit("02_lookup_" + cid.replace("-", "_"),
                     {"chunk_id": cid, "lookup_q": lookup_q,
                      "count": len(lj["chunks"]),
                      "matches": [y["chunk_id"] for y in lj["chunks"]
                                  if y["chunk_id"] == cid]})
            result["steps"]["lookup"] = {k: {"chunks": v["chunks"]} for k, v in look.items()}
            for x in cits:
                cid = x["chunk_id"]
                matched = [y for y in look[cid]["chunks"] if y["chunk_id"] == cid]
                check("回查命中 " + cid, bool(matched), "未找到该真实 chunk_id")
                if matched:
                    y = matched[0]
                    check("回查 doc_id 一致 " + cid, y["doc_id"] == x["doc_id"])
                    check("回查 unit_index 一致 " + cid, y["unit_index"] == x["unit_index"])
                    check("回查 source_path 一致 " + cid, y["source_path"] == x["source_path"])
                    check("回查 locator 一致 " + cid, y["locator"] == x["locator"])
                    check("回查保留原始来源路径 " + cid, bool(y["source_path"]))

            # ---- 3. verify_citations：真实引用可解析，伪造引用被拒 ----------
            from src.contracts import TrustedContext
            from src.persistence.seed import SYN
            from src.rag.source import build_rag_service
            ctx = TrustedContext.from_session("U-SYN-A", "student", SYN["tenant"],
                                              ("C1-SYN",), "TRC-ACCEPT", "REQ-ACCEPT")
            svc = build_rag_service("library", ctx, db_path=REAL_DB)
            real_ids = [x["chunk_id"] for x in cits]
            v_ok = svc.verify_citations(real_ids)
            v_bad = svc.verify_citations(["REAL-doc_nope-999", "CH-SYN-002"])
            emit("03_verify_citations", {"real": v_ok, "forged": v_bad})
            result["steps"]["verify"] = {"real": v_ok, "forged": v_bad}
            check("真实引用全部 RESOLVED", v_ok["all_resolved"] is True, str(v_ok))
            check("伪造引用全部 NOT_FOUND_FABRICATED",
                  v_bad["all_resolved"] is False and
                  all(s == "NOT_FOUND_FABRICATED" for s in v_bad["per_id"].values()), str(v_bad))

            # ---- 4. Office 转换副本来源追溯（真实库，走真实 HTTP）----------
            q4 = "二极管 转换副本"
            r4 = turn(c, "T-ACCEPT-4", q4)
            j4 = r4.json()
            emit("04_agent_office_conversion", j4)
            result["steps"]["office_conversion_agent"] = j4
            check("转换副本问法走真实库", j4["rag_source"] == "library")
            conv = [x for x in j4["rag_citations"] if x.get("is_converted_copy")]
            lj4 = c.get("/api/rag/library", params={"q": q4, "limit": 50},
                        headers=SA).json()
            conv_l = [y for y in lj4["chunks"] if y.get("is_converted_copy")]
            emit("04b_standalone_conversion", {"n": len(conv_l),
                  "first": {k: conv_l[0].get(k) for k in
                            ("chunk_id", "source_path", "original_path",
                             "retrieval_copy_path", "source_type", "title", "locator")}
                  if conv_l else None})
            result["steps"]["office_conversion_standalone"] = {"chunks": conv_l}
            check("独立入口能查到转换副本", bool(conv_l), "n=" + str(len(conv_l)))
            if conv_l:
                y = conv_l[0]
                check("转换副本明确标识 office_conversion_copy",
                      y["source_type"] == "office_conversion_copy", str(y["source_type"]))
                check("转换副本标题前缀【转换副本】", str(y["title"]).startswith("【转换副本】"))
                check("原始 PPT 路径回查正确",
                      str(y["original_path"]).lower().endswith((".ppt", ".pptx")),
                      str(y["original_path"]))
                check("实际检索副本为 PDF",
                      str(y["retrieval_copy_path"]).lower().endswith(".pdf"),
                      str(y["retrieval_copy_path"]))
                check("PDF 页码定位", "页" in str(y["locator"]), str(y["locator"]))
            check("Agent 引用的转换副本同样标注",
                  all(x.get("source_type") == "office_conversion_copy" and
                      str(x.get("title", "")).startswith("【转换副本】") for x in conv)
                  if conv else True)

            # ---- 5. 真实库未命中 → 不引用合成资料（HTTP）-------------------
            # 全量真实库 98,466 条上下文，中文 bigram OR 检索对「怎么 / 理解」
            # 几乎必然命中；无法在全量库上稳定构造「未命中」。用【受控迷你
            # 真实库】复现：同样 init_db 表结构 / 同样 FTS5 / 同样 Agent 主图，
            # 唯一差别是 FTS 行被控制为 0 命中。真实 HTTP + 真实 SQLite，
            # 不是 Mock；明确标注数据来源。
            mini_db = os.path.join(EV, tag + "-mini-library.db")
            mini_obj = os.path.join(EV, tag + "-mini-obj.png")
            _build_mini_library(mini_db, mini_obj)
            env_prev = os.environ.get("V2_LIBRARY_DB")
            os.environ["V2_LIBRARY_DB"] = mini_db
            app_mini = V2Application(os.path.join(EV, tag + "-mini.db"),
                                     os.path.join(EV, tag + "-mini-ckpt.db"),
                                     os.path.join(EV, tag + "-mini-trace.jsonl"))
            srv5, th5, base5 = serve(app_mini)
            try:
                with httpx.Client(base_url=base5, timeout=20.0) as c5:
                    hm = c5.get("/api/health").json()
                    q5 = "QXZZVNV怎么理解"
                    r5 = turn(c5, "T-ACCEPT-5", q5)
                    j5 = r5.json()
                    emit("05_real_miss_no_synthetic",
                         {"mode": "controlled mini library (real HTTP + real SQLite, NOT mock)",
                          "mini_db": mini_db, "mini_db_bytes": os.path.getsize(mini_db),
                          "health": hm, "turn": j5})
                    result["steps"]["miss"] = {
                        "mode": "controlled mini library (real HTTP + real SQLite, NOT mock)",
                        "health": hm, "turn": j5}
                    check("受控库仍走真实库模式", hm["rag_source"] == "library" and
                          hm["rag_library_available"] is True)
                    check("未命中仍走真实库模式", j5["rag_source"] == "library")
                    check("未命中为任务书兜底，不是真实引用",
                          j5["retrieval_status"] == "MISS_TASKBOOK_FALLBACK",
                          "retrieval_status=" + str(j5["retrieval_status"]))
                    check("未命中 data_source = current_task_book",
                          j5["data_source"] == "current_task_book")
                    check("未命中不返回真实引用", j5["rag_citations"] == [])
                    check("未命中不冒充合成资料",
                          "CH-SYN" not in json.dumps(j5, ensure_ascii=False) and
                          "synthetic/lesson" not in json.dumps(j5, ensure_ascii=False))
                    check("未命中给任务书兜底答案", "任务书" in j5["answer"], j5["answer"][:120])
            finally:
                srv5.shutdown(); srv5.server_close(); th5.join(timeout=5)
                os.environ["V2_LIBRARY_DB"] = REAL_DB

            # ---- 6. 旧语料显式回退：另一个真实 HTTP server ------------------
            # 用 use_rag=True 显式切回原合成语料；默认链路不受影响。
            app_syn = V2Application(os.path.join(EV, tag + "-syn.db"),
                                    os.path.join(EV, tag + "-syn-ckpt.db"),
                                    os.path.join(EV, tag + "-syn-trace.jsonl"),
                                    use_rag=True)
            srv2, th2, base2 = serve(app_syn)
            try:
                with httpx.Client(base_url=base2, timeout=20.0) as c2:
                    hs = c2.get("/api/health").json()
                    js = turn(c2, "T-ACCEPT-SYN", "轨迹规划如何理解").json()
                    emit("06_explicit_synthetic_rollback", {"health": hs, "turn": js})
                    result["steps"]["synthetic_rollback"] = {"health": hs, "turn": js}
                    check("显式 use_rag=True → synthetic", hs["rag_source"] == "synthetic")
                    # 旧语料模式：CourseRAGService 返回 pydantic SearchResult，
                    # 没有 rag_provenance，故 rag_citations 为空；答案里的
                    # synthetic/lesson_stepN.md#sec1 定位串才是合成语料证据。
                    check("回退后旧语料检索仍工作",
                          js["rag_source"] == "synthetic" and
                          js["retrieval_status"] == "HIT" and
                          js["data_source"] == "authorized_course_material" and
                          "synthetic/lesson" in json.dumps(js, ensure_ascii=False),
                          "retrieval_status=" + str(js["retrieval_status"]))
                    check("回退模式 health 仍诚实", hs["rag_default"] == "library")
            finally:
                srv2.shutdown(); srv2.server_close(); th2.join(timeout=5)

            # ---- 7. 真实库不可用 → 显式错误，不静默回退 --------------------
            missing = os.path.join(EV, "definitely-missing-library.db")
            if os.path.exists(missing):
                os.remove(missing)
            os.environ["V2_LIBRARY_DB"] = missing
            app_bad = V2Application(os.path.join(EV, tag + "-bad.db"),
                                    os.path.join(EV, tag + "-bad-ckpt.db"),
                                    os.path.join(EV, tag + "-bad-trace.jsonl"))
            srv3, th3, base3 = serve(app_bad)
            try:
                with httpx.Client(base_url=base3, timeout=20.0) as c3:
                    hb = c3.get("/api/health").json()
                    jb = turn(c3, "T-ACCEPT-BAD", "第二步如何理解").json()
                    emit("07_library_unavailable", {"health": hb, "turn": jb})
                    result["steps"]["unavailable"] = {"health": hb, "turn": jb}
                    check("不可用状态可观测", hb["rag_library_available"] is False)
                    check("不可用时仍声明默认真实库（不静默改来源）", hb["rag_source"] == "library")
                    check("不可用时显式 FAIL_DB", jb["error_code"] == "FAIL_DB",
                          "error_code=" + str(jb["error_code"]))
                    check("不可用时显式 REAL_LIBRARY_UNAVAILABLE",
                          jb["retrieval_status"] == "REAL_LIBRARY_UNAVAILABLE")
                    check("不可用时无引用", jb["rag_citations"] == [] and jb["data_source"] == "none")
                    check("不可用时明确不冒充真实引用",
                          "不会改用合成资料冒充真实引用" in jb["answer"])
                    check("不可用时未混入合成资料",
                          "CH-SYN" not in json.dumps(jb, ensure_ascii=False))
            finally:
                srv3.shutdown(); srv3.server_close(); th3.join(timeout=5)
                os.environ["V2_LIBRARY_DB"] = REAL_DB

            # ---- 8. 回归护栏：独立入口仍可用，裸 /api/rag/search 仍合成 ----
            bare = c.get("/api/rag/search", params={"q": "轨迹规划"}, headers=SA).json()
            scoped = c.get("/api/rag/search", params={"q": "第二步", "scope": "library"},
                           headers=SA).json()
            emit("08_guards", {"bare_keys": sorted(bare.keys()),
                               "bare_local_substitute": bare.get("local_substitute"),
                               "scoped_real": scoped.get("real"),
                               "scoped_scope": scoped.get("scope")})
            result["steps"]["guards"] = {"bare": bare, "scoped": scoped}
            check("裸 /api/rag/search 保持合成语料（旧契约）",
                  bare.get("local_substitute") is True and "scope" not in bare)
            check("scope=library 显式入口仍返回真实资料",
                  scoped.get("real") is True and scoped.get("scope") == "library")

            # ---- 9. 权限护栏：伪造身份被拒 ---------------------------------
            forged = turn(c, "T-ACCEPT-FORGE", "第二步如何理解",
                          user_id="U-SYN-B", class_scope_ids=["C2-SYN"])
            fj = forged.json()
            emit("09_forged_identity", fj)
            result["steps"]["forged_identity"] = fj
            check("伪造身份字段 400 FAIL_SCHEMA",
                  forged.status_code == 400 and fj["fail_code"] == "FAIL_SCHEMA")
            check("服务端注入身份不可被参数绕过",
                  "class_scope_ids" in fj["detail"]["leaked_identity_fields"])

        total = len(CHECK_LOG)
        failed = [x for x in CHECK_LOG if not x["ok"]]
        result["summary"] = {"checks": total, "passed": total - len(failed),
                             "failed": len(failed), "ok": not failed}
        emit("SUMMARY", result["summary"])
        with open(os.path.join(EV, "rag-real-default-01-acceptance.json"), "w",
                  encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return 0 if not failed else 1
    finally:
        srv.shutdown(); srv.server_close(); th.join(timeout=5)
        if env_backup[0] is None:
            os.environ.pop("V2_LIBRARY_DB", None)
        else:
            os.environ["V2_LIBRARY_DB"] = env_backup[0]
        if env_backup[1] is not None:
            os.environ["V2_RAG_SOURCE"] = env_backup[1]


if __name__ == "__main__":
    sys.exit(main())
