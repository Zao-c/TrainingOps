# -*- coding: utf-8 -*-
"""RAG-REAL-AUTHZ-02 最终验收：班级 -> 课程 -> 资料 授权隔离，全部走真实 HTTP。

这不是 Mock：真实 ThreadingHTTPServer（127.0.0.1 回环）+ 真实 httpx + 真实
assets/real/library.db（156,782,592 字节 / 530 文档 / 98,466 上下文 / 443 SAFE）。

覆盖任务书 9 条业务验收：
  1. 一班学生检索自己被授权课程资料（/api/agent/turn -> 主图 -> 真实库 -> 引用）
  2. 二班学生不能检索一班独有资料（命中必须落在自身 scope 内）
  3. 合法公共资料仅在显式 material_shares 下共享（doc_df530d4ea4f229c3）
  4. SAFE != 所有班级可访问（SAFE 但未授权课程仍不可见）
  5. 未授权资料不进入知识回答与引用结果
  6. 文档详情/图片直链不能绕过权限（越权与不存在同形 404）
  7. 已授权资料能完成问答 / 证据回查 / 来源定位
  8. 旧检索显式回退（synthetic/none）、任务书兜底不回归
  9. PostgreSQL 集成：凭据不可用 -> 如实写 NOT PERFORMED（不用 SQLite 冒充）
外加：伪造身份字段 400 FAIL_SCHEMA、伪造/跨班引用 NOT_FOUND_FABRICATED。

运行（V2 仓库根）：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_rag_authz_02.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx

from src.api.app import DEMO_SESSIONS, V2Application, make_server
from src.authz import MATERIAL_SCOPE_CONTRACT_VERSION, resolve_material_scope
from src.contracts import TrustedContext

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}

# 真实库里的固定样本（由 scripts 之外的只读探针在同一份 156MB 库上取得）
A_EXCLUSIVE_DOC = "doc_a418fea4ab78483f"     # ELEC 第3周_教师逐字稿.docx, SAFE/indexed
SHARED_DOC = "doc_df530d4ea4f229c3"          # ELEC 第1周_教师讲稿.docx, 显式 share
NEEDS_REVIEW_DOC = "doc_63e7e9ebc7873091"    # ROB-OFL 指令功能数据.docx, 65,231 ctx
BLOCKED_DOC = "doc_3036d4953cb78704"         # ELEC 刷卡记录（参考）.docx, BLOCKED:bank_card
# 越权反例素材必须是「只被一班课程文档引用」的图：assets 与 documents 是
# 多对多（occurrences），同一张图可能同时出现在 ELEC 与 ROB-OP 课件里
# （img_d8fd077d087ce591 就同时被 4 个 ROB-OP 文档引用，二班拿到 200 是正确的）。
# img_fb0d36a022d5cd31 / img_9764ed9af07d2b41 的 occurrences 全部落在 ELEC。
ASSET_ELEC = "img_fb0d36a022d5cd31"          # ELEC ONLY（first_doc doc_997ebaf3d240b921）
ASSET_ROBOP = "img_f6dfbed0b7ea6252"         # ROB-OP ONLY（doc_563e12932fda074f）

CHECKS: list = []


def emit(step: str, obj) -> None:
    print(json.dumps({"step": step, **obj}, ensure_ascii=False), flush=True)


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": detail})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": detail})
    if not cond:
        raise AssertionError(name + ": " + detail)


def turn(c, tid: str, message: str, headers=SA, **extra):
    body = {"mode": "start", "thread_id": tid, "message": message}
    body.update(extra)
    return c.post("/api/agent/turn", headers=headers, json=body)


def serve(app):
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def scope_of(app, token: str):
    """同一套服务端解析（src/authz/scope.py）；不接受任何客户端参数。"""
    s = DEMO_SESSIONS[token]
    ctx = TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                      s["class_scope_ids"], "TRC-ACCEPT", "REQ-ACCEPT")
    with app.Session() as session:
        return resolve_material_scope(session, ctx)


def admitted(scope, cit: dict) -> bool:
    return bool(scope.admits_doc(cit.get("doc_id"), cit.get("course_code")))


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real library db missing: " + REAL_DB})
        return 2
    prev_env = (os.environ.get("V2_LIBRARY_DB"), os.environ.get("V2_RAG_SOURCE"))
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "authz-accept-exports")
    tag = "accept-rag-authz-02"
    app = V2Application(os.path.join(EV, tag + ".db"),
                        os.path.join(EV, tag + "-ckpt.db"),
                        os.path.join(EV, tag + "-trace.jsonl"))
    srv, th, base = serve(app)
    result = {"task": "RAG-REAL-AUTHZ-02", "base": base, "real_db": REAL_DB,
              "real_db_bytes": os.path.getsize(REAL_DB), "checks": CHECKS, "steps": {}}
    try:
        with httpx.Client(base_url=base, timeout=40.0) as c:
            # ---------------- 0. 授权装配可观测 ----------------
            hj = c.get("/api/health").json()
            emit("00_health", hj)
            result["steps"]["health"] = hj
            check("默认真实库", hj["rag_source"] == "library")
            check("真实库可用", hj["rag_library_available"] is True)
            check("授权已装配 authz_enforced=true", hj["authz_enforced"] is True)
            check("授权表已 provisioned", hj["authz_provisioned"] is True)
            check("授权契约版本",
                  hj["authz_contract_version"] == MATERIAL_SCOPE_CONTRACT_VERSION)
            sa_scope = scope_of(app, "demo-student-a")
            sb_scope = scope_of(app, "demo-student-b")
            t_scope = scope_of(app, "demo-teacher-1")
            emit("00_scopes", {"student_a": sa_scope.to_dict(),
                               "student_b": sb_scope.to_dict(),
                               "teacher": t_scope.to_dict()})
            result["steps"]["scopes"] = {"student_a": sa_scope.to_dict(),
                                         "student_b": sb_scope.to_dict(),
                                         "teacher": t_scope.to_dict()}
            check("一班授权含 ELEC", "ELEC" in sa_scope.course_codes, str(sa_scope.course_codes))
            check("二班不含 ELEC（仅 ROB-OP + 单文档）",
                  "ELEC" not in sb_scope.course_codes, str(sb_scope.course_codes))
            check("二班唯一课程 ROB-OP", tuple(sb_scope.course_codes) == ("ROB-OP",))
            check("公共资料显式共享给两个班",
                  SHARED_DOC in sa_scope.shared_doc_ids and SHARED_DOC in sb_scope.shared_doc_ids)
            check("教师受自身班级约束（不含 ROB-OP）", "ROB-OP" not in t_scope.course_codes)

            # ---------------- 1. 一班：提问 -> 主图 -> 真库 -> 答案 -> 引用 ----
            q1 = "整流滤波稳压如何理解"
            j1 = turn(c, "T-AZ-1", q1).json()
            emit("01_agent_turn_class_one", j1)
            result["steps"]["class_one_turn"] = j1
            check("HTTP 200 / ok", j1["ok"] is True)
            check("意图走检索节点", j1["intent"] == "ASK_STEP_KNOWLEDGE", str(j1["intent"]))
            check("来源真实库", j1["rag_source"] == "library")
            check("检索命中", j1["retrieval_status"] == "HIT", str(j1["retrieval_status"]))
            check("无错误码", j1["error_code"] in (None, ""), str(j1["error_code"]))
            cits1 = j1["rag_citations"]
            check("返回真实引用", bool(cits1), "n=" + str(len(cits1)))
            check("引用均为 REAL-*", all(x["chunk_id"].startswith("REAL-") for x in cits1))
            check("引用全部为 SAFE/indexed",
                  all(x["sensitive_status"] == "SAFE" and x["extract_status"] == "indexed"
                      for x in cits1))
            check("引用全部落在本人授权范围内",
                  all(admitted(sa_scope, x) for x in cits1),
                  str([(x["doc_id"], x["course_code"]) for x in cits1]))
            check("来源追溯字段齐全",
                  all(all(k in x for k in ("doc_id", "source_path", "retrieval_copy_path",
                                           "rel_path", "unit_index", "locator",
                                           "source_type", "context_text")) for x in cits1))
            check("引用带页码/段落/幻灯片定位",
                  all(x["locator"] for x in cits1))
            check("未混入合成语料", "CH-SYN" not in json.dumps(j1, ensure_ascii=False))

            # ---------------- 2. 来源回查（真实 HTTP）----------------------
            look_ok = 0
            for x in cits1:
                cid = x["chunk_id"]
                lq = x.get("heading") or q1
                lj = c.get("/api/rag/library", params={"q": lq, "limit": 50},
                           headers=SA).json()
                hit = [y for y in lj["chunks"] if y["chunk_id"] == cid]
                emit("02_lookup", {"chunk_id": cid, "lookup_q": lq,
                                   "found": bool(hit), "count": len(lj["chunks"])})
                check("回查命中 " + cid, bool(hit))
                y = hit[0]
                check("回查 doc_id 一致 " + cid, y["doc_id"] == x["doc_id"])
                check("回查 unit_index 一致 " + cid, y["unit_index"] == x["unit_index"])
                check("回查 locator 一致 " + cid, y["locator"] == x["locator"])
                look_ok += 1
            check("全部引用可回查", look_ok == len(cits1), str(look_ok) + "/" + str(len(cits1)))

            # ---------------- 3. 敏感状态过滤（真实库上的真实未命中）---------
            # '发票' 只命中 BLOCKED:phone_cn 文档；'刷卡' 只命中 BLOCKED:bank_card 文档。
            # 这两条是真实全量库上稳定复现的「未命中」，不是受控迷你库。
            from src.library.search import _fts_query
            bx, _ = _fts_query("发票")
            nx, _ = _fts_query("本手册中包含的信息如有变更")
            con = sqlite3.connect(REAL_DB)
            try:
                blocked_hits = con.execute(
                    "select count(*) from assets_fts where assets_fts match ?",
                    (bx,)).fetchone()[0]
                nr_rows = con.execute(
                    "select count(*) from assets_fts where assets_fts match ? and doc_id=?",
                    (nx, NEEDS_REVIEW_DOC)).fetchone()[0]
            finally:
                con.close()
            check("BLOCKED 文档确实在 FTS 索引里（不是没索引）", blocked_hits >= 1,
                  "fts_rows=" + str(blocked_hits))
            check("NEEDS_REVIEW 文档确实在 FTS 索引里", nr_rows >= 1,
                  "fts_rows=" + str(nr_rows))
            # 注：HTTP 那层加「怎么理解」会引入 bigram '怎么/理解'，FTS5 是 OR
            # 召回，仍会命中别的 SAFE 文档——那是正常检索，不是越权。所以这里
            # 分两层断言：① HTTP 主图任何身份都拿不到 BLOCKED 文档；② 服务层
            # 用只含敏感文档 bigram 的查询（'发票'）必须 0 命中（同库同 FTS，
            # 证明过滤发生在 SQL 而非「本来就没索引」）。
            for ident, hdrs in (("A", SA), ("B", SB)):
                jb = turn(c, "T-AZ-BLK-" + ident, "发票怎么理解", headers=hdrs).json()
                emit("03_blocked_" + ident,
                     {"retrieval_status": jb["retrieval_status"],
                      "docs": [x["doc_id"] for x in jb["rag_citations"]],
                      "any_non_safe": [x["sensitive_status"] for x in jb["rag_citations"]
                                       if x["sensitive_status"] != "SAFE"]})
                ids = [x["doc_id"] for x in jb["rag_citations"]]
                check("BLOCKED 文档不进入引用 " + ident, BLOCKED_DOC not in ids, str(ids))
                check("引用里没有非 SAFE 片段 " + ident,
                      all(x["sensitive_status"] == "SAFE" for x in jb["rag_citations"]))
                check("BLOCKED 未命中不冒充合成 " + ident,
                      "CH-SYN" not in json.dumps(jb, ensure_ascii=False))

            # NEEDS_REVIEW 文档在 A 的课程范围（ROB-OFL）内，但状态不允许进入检索。
            from src.rag.service import CourseRAGService
            from src.rag.seed import build_syn_index
            from src.rag.source import build_rag_service
            s = DEMO_SESSIONS["demo-student-a"]
            ctx_a = TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                                s["class_scope_ids"], "TRC-ACCEPT", "REQ-ACC")
            svc_a = build_rag_service("library", ctx_a, db_path=REAL_DB,
                                      material_scope=sa_scope)
            tv_a = sorted(CourseRAGService(build_syn_index(), ctx_a)
                          .derive_allowed_task_versions())[0]
            r_blk = svc_a.search("发票", tv_a, top_k=20)
            emit("03_blocked_service_level",
                 {"query": "发票", "resolved": r_blk.get("resolved"),
                  "reason": r_blk.get("reason"),
                  "docs": [x["doc_id"] for x in (r_blk.get("citations") or [])]})
            check("敏感-only 查询在服务层 0 命中（真过滤，不是没索引）",
                  (r_blk.get("citations") or []) == [], str(r_blk.get("reason")))
            r_nr = svc_a.search("本手册中包含的信息如有变更", tv_a, top_k=20)
            nr_ids = [x["doc_id"] for x in (r_nr.get("citations") or [])]
            emit("03_needs_review", {"query": "本手册中包含的信息如有变更",
                                     "n": len(nr_ids),
                                     "contains_needs_review_doc": NEEDS_REVIEW_DOC in nr_ids,
                                     "docs": nr_ids[:10]})
            check("NEEDS_REVIEW 文档即使课程已授权也不进入检索",
                  NEEDS_REVIEW_DOC not in nr_ids, str(nr_ids[:5]))

            # ---------------- 4. 二班隔离：命中必须落在自身 scope -------------
            for q in ("整流滤波稳压如何理解", "二极管怎么理解", "电容充放电怎么理解"):
                jb = turn(c, "T-AZ-ISO-" + q, q, headers=SB).json()
                ids = [x["doc_id"] for x in jb["rag_citations"]]
                courses = sorted({x["course_code"] for x in jb["rag_citations"]})
                emit("04_class_two_isolation",
                     {"query": q, "retrieval_status": jb["retrieval_status"],
                      "n": len(ids), "courses": courses, "docs": ids})
                check("二班命中全部被授权 " + q,
                      all(admitted(sb_scope, x) for x in jb["rag_citations"]),
                      str([(x["doc_id"], x["course_code"]) for x in jb["rag_citations"]]))
                check("二班看不到一班独占文档 " + q, A_EXCLUSIVE_DOC not in ids, str(ids))
                check("二班响应不含一班独占路径 " + q,
                      "第3周_教师逐字稿" not in json.dumps(jb, ensure_ascii=False))
                check("二班响应不含合成语料 " + q,
                      "CH-SYN" not in json.dumps(jb, ensure_ascii=False))
            # SAFE != 可访问：二班请求「ELEC 独占文档」的 title 关键词仍拿不到它
            jsafe = turn(c, "T-AZ-ISO-SAFE", "第3周 教师逐字稿怎么理解", headers=SB).json()
            check("SAFE 但未授权课程/文档仍不可见",
                  A_EXCLUSIVE_DOC not in [x["doc_id"] for x in jsafe["rag_citations"]],
                  str([x["doc_id"] for x in jsafe["rag_citations"]]))

            # ---------------- 5. 文档盘点 / 详情 / 图片直链越权 ----------------
            dj = c.get("/api/library/documents", params={"limit": 500}, headers=SB).json()
            b_docs = {d["doc_id"] for d in dj["documents"]}
            emit("05_documents_class_two",
                 {"total": dj["total"], "shown": len(dj["documents"]),
                  "contains_class_one_exclusive": A_EXCLUSIVE_DOC in b_docs,
                  "authz_enforced": dj.get("authz_enforced")})
            check("二班文件盘点按授权过滤", A_EXCLUSIVE_DOC not in b_docs)
            check("二班文件盘点 total 同口径", dj["total"] == len(dj["documents"]),
                  str(dj["total"]) + " vs " + str(len(dj["documents"])))
            check("二班文件盘点仍含已授权资料（不是全关死）",
                  any(d["course_code"] == "ROB-OP" for d in dj["documents"]))
            da = c.get("/api/library/documents", params={"limit": 500}, headers=SA).json()
            check("一班文件盘点含本班资料",
                  A_EXCLUSIVE_DOC in {d["doc_id"] for d in da["documents"]})
            check("两个班的文件盘点规模不同（确实按班过滤）",
                  da["total"] != dj["total"], str(da["total"]) + " vs " + str(dj["total"]))

            for path in ("/api/library/asset", "/api/library/image"):
                denied = c.get(path, params={"asset_id": ASSET_ELEC}, headers=SB)
                missing = c.get(path, params={"asset_id": "img_nope_absent"}, headers=SB)
                emit("05_asset_denied" + path.replace("/", "_"),
                     {"status": denied.status_code, "body_head": denied.text[:160]})
                check("越权直链 404 " + path, denied.status_code == 404,
                      str(denied.status_code))
                check("不存在同形 404 " + path, missing.status_code == 404)
                dm = denied.json()["error"]["message"].replace(ASSET_ELEC, "<ID>")
                mm = missing.json()["error"]["message"].replace("img_nope_absent", "<ID>")
                check("越权与不存在不可区分 " + path, dm == mm, dm + " != " + mm)
                check("越权响应不泄漏存在性 " + path,
                      "rel_path" not in denied.text and "source_root" not in denied.text)
                ok = c.get(path, params={"asset_id": ASSET_ELEC}, headers=SA)
                check("本班直链仍可用 " + path, ok.status_code == 200, str(ok.status_code))

            r_student = c.post("/api/library/reuse", headers=SB,
                               json={"asset_ids": [ASSET_ELEC], "title": "x"})
            check("学生不能导出课件", r_student.status_code == 403)
            r_teacher_cross = c.post("/api/library/reuse", headers=TEACHER,
                                     json={"asset_ids": [ASSET_ROBOP], "title": "跨班复用"})
            emit("05_reuse_teacher_cross",
                 {"status": r_teacher_cross.status_code, "body": r_teacher_cross.json()})
            check("教师也不能导出跨班素材", r_teacher_cross.status_code == 403,
                  str(r_teacher_cross.status_code))
            check("跨班导出 FAIL_AUTHZ",
                  r_teacher_cross.json()["error"]["code"] == "FAIL_AUTHZ")
            r_teacher_own = c.post("/api/library/reuse", headers=TEACHER,
                                   json={"asset_ids": [ASSET_ELEC], "title": "本班复用"})
            check("本班素材仍可导出（能力不回归）", r_teacher_own.status_code == 200,
                  str(r_teacher_own.status_code))

            # 直连 RAG 入口越权：二班可以拿到**自己** ROB-OP 的片段（能力不回归），
            # 但一条 ELEC/RAG-V1/PLAN-918/ROB-OFL 的片段都不许出现。
            for url in ("/api/rag/library", "/api/rag/search"):
                params = {"q": "整流滤波稳压", "limit": 20}
                if url.endswith("/search"):
                    params["scope"] = "library"
                rb = c.get(url, params=params, headers=SB).json()
                chunks = rb["chunks"] if url.endswith("/library") else rb["result"]["chunks"]
                codes = sorted({x.get("course_code") for x in chunks})
                emit("05_rag_entry", {"url": url, "n": len(chunks), "codes": codes,
                                      "authz_enforced": rb.get("authz_enforced")})
                check("RAG 入口不返回一班独占文档 " + url,
                      A_EXCLUSIVE_DOC not in json.dumps(rb, ensure_ascii=False))
                check("RAG 入口片段全部落在二班授权内 " + url,
                      all(admitted(sb_scope, x) for x in chunks),
                      str([(x.get("doc_id"), x.get("course_code")) for x in chunks]))
                check("RAG 入口仍返回本班素材（不是全关死） " + url,
                      any(x.get("course_code") == "ROB-OP" for x in chunks))
                check("RAG 入口标记 authz_enforced=true " + url,
                      rb.get("authz_enforced") is True)

            # ---------------- 6. 引用回查：真实引用可解析，跨班/伪造不可 ------
            from src.rag.source import build_rag_service as build_svc
            s_b = DEMO_SESSIONS["demo-student-b"]
            ctx_b = TrustedContext.from_session(s_b["user_id"], s_b["role"], "TENANT-SYN",
                                                s_b["class_scope_ids"], "TRC-ACCEPT", "REQ-ACB")
            svc_b = build_svc("library", ctx_b, db_path=REAL_DB, material_scope=sb_scope)
            real_ids = [x["chunk_id"] for x in cits1]
            v_ok = svc_a.verify_citations(real_ids)
            v_cross = svc_b.verify_citations(real_ids)
            v_forged = svc_a.verify_citations(["REAL-doc_nope-999", "CH-SYN-002"])
            emit("06_verify", {"a_real": v_ok, "b_cross": v_cross, "forged": v_forged})
            result["steps"]["verify"] = {"a_real": v_ok, "b_cross": v_cross,
                                         "forged": v_forged}
            check("一班真实引用全部 RESOLVED", v_ok["all_resolved"] is True, str(v_ok))
            check("二班回查一班引用全部失败", v_cross["all_resolved"] is False, str(v_cross))
            # 二班回查一班的引用：凡是「一班私课文档」的引用一律
            # NOT_FOUND_FABRICATED；显式 share 给两个班的文档仍应 RESOLVED
            # ——这恰好把「共享不是漏洞、私课不越权」同时锁住。
            shared_ids = [cid for cid in real_ids if SHARED_DOC in cid]
            private_ids = [cid for cid in real_ids if SHARED_DOC not in cid]
            check("二班回查一班私课引用全部 NOT_FOUND_FABRICATED",
                  bool(private_ids) and all(v_cross["per_id"][cid] == "NOT_FOUND_FABRICATED"
                                            for cid in private_ids),
                  str(v_cross["per_id"]))
            check("显式共享文档的引用跨班仍可解析（共享语义正确）",
                  all(v_cross["per_id"][cid] == "RESOLVED" for cid in shared_ids),
                  str(shared_ids) + " " + str(v_cross["per_id"]))
            check("伪造引用 NOT_FOUND_FABRICATED",
                  all(s == "NOT_FOUND_FABRICATED" for s in v_forged["per_id"].values()))

            # ---------------- 7. 旧检索显式回退 / 任务书兜底不回归 -------------
            for src_name, expect in (("synthetic", "CH-SYN"), ("none", "EV-SYN")):
                app_rb = V2Application(os.path.join(EV, tag + "-" + src_name + ".db"),
                                       os.path.join(EV, tag + "-" + src_name + "-ckpt.db"),
                                       os.path.join(EV, tag + "-" + src_name + "-trace.jsonl"),
                                       rag_source=src_name)
                srv_rb, th_rb, base_rb = serve(app_rb)
                try:
                    with httpx.Client(base_url=base_rb, timeout=40.0) as cr:
                        hr = cr.get("/api/health").json()
                        jr = turn(cr, "T-AZ-RB-" + src_name, "轨迹规划如何理解").json()
                        emit("07_rollback_" + src_name, {"health_rag_source": hr["rag_source"],
                                                         "turn": jr})
                        check("显式回退生效 " + src_name, hr["rag_source"] == src_name)
                        check("默认来源仍声明 library " + src_name,
                              hr["rag_default"] == "library")
                        blob = json.dumps(jr, ensure_ascii=False)
                        if src_name == "synthetic":
                            check("旧合成语料仍可检索",
                                  jr["retrieval_status"] == "HIT" and "synthetic/lesson" in blob,
                                  str(jr["retrieval_status"]))
                        else:
                            # none = rag_service=None 的历史路径：走
                            # search_lesson_materials 的 EV-SYN-* 业务资料桩，
                            # 答案前缀固定「合成资料：」，rag_enabled=false。
                            check("none 模式沿用业务资料桩（非真实库）",
                                  jr["rag_enabled"] is False
                                  and "合成资料：" in str(jr.get("answer") or ""),
                                  str(jr.get("answer"))[:60])
                            check("none 模式不出现真实库引用", jr["rag_citations"] == [])
                        check("回退模式不混入真实库引用 " + src_name,
                              "REAL-" not in blob)
                finally:
                    srv_rb.shutdown(); srv_rb.server_close(); th_rb.join(timeout=5)

            # ---------------- 8. 真实库不可用 -> 显式错误 --------------------
            missing_db = os.path.join(EV, "definitely-missing-library.db")
            if os.path.exists(missing_db):
                os.remove(missing_db)
            os.environ["V2_LIBRARY_DB"] = missing_db
            app_bad = V2Application(os.path.join(EV, tag + "-bad.db"),
                                    os.path.join(EV, tag + "-bad-ckpt.db"),
                                    os.path.join(EV, tag + "-bad-trace.jsonl"))
            srv_bad, th_bad, base_bad = serve(app_bad)
            try:
                with httpx.Client(base_url=base_bad, timeout=40.0) as cb:
                    hb = cb.get("/api/health").json()
                    jbad = turn(cb, "T-AZ-BAD", "第二步如何理解").json()
                    emit("08_unavailable", {"health": hb, "turn": jbad})
                    check("不可用可观测", hb["rag_library_available"] is False)
                    check("不可用时显式 FAIL_DB", jbad["error_code"] == "FAIL_DB",
                          str(jbad["error_code"]))
                    check("不可用时 REAL_LIBRARY_UNAVAILABLE",
                          jbad["retrieval_status"] == "REAL_LIBRARY_UNAVAILABLE")
                    check("不可用时无引用", jbad["rag_citations"] == []
                          and jbad["data_source"] == "none")
                    check("不可用时未静默回退合成",
                          "CH-SYN" not in json.dumps(jbad, ensure_ascii=False))
            finally:
                srv_bad.shutdown(); srv_bad.server_close(); th_bad.join(timeout=5)
                os.environ["V2_LIBRARY_DB"] = REAL_DB

            # ---------------- 9. 伪造身份字段被服务端拒绝 --------------------
            forged = turn(c, "T-AZ-FORGE", "第二步如何理解",
                          user_id="U-SYN-B", class_scope_ids=["C2-SYN"])
            fj = forged.json()
            emit("09_forged_identity", fj)
            check("伪造身份 400", forged.status_code == 400, str(forged.status_code))
            check("伪造身份 FAIL_SCHEMA", fj.get("fail_code") == "FAIL_SCHEMA")
            check("泄漏的字段被点名",
                  "class_scope_ids" in fj["detail"]["leaked_identity_fields"])

            # ---------------- 10. PostgreSQL 集成门（诚实 NOT PERFORMED）------
            pg_env = {k: ("<set>" if os.environ.get(k) else "")
                      for k in ("V2_PG_ITEST", "V2_PG_MIG_DSN", "V2_PG_CORE_DSN",
                                "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN")}
            pg_done = (os.environ.get("V2_PG_ITEST") == "1"
                       and bool(os.environ.get("V2_PG_MIG_DSN")))
            emit("10_pg_gate", {"env": pg_env, "performed": pg_done})
            result["steps"]["pg_gate"] = {
                "env": pg_env, "performed": pg_done,
                "status": ("PERFORMED" if pg_done else
                           "NOT PERFORMED (no V2_PG_ITEST=1 / V2_PG_*_DSN in this "
                           "environment; SQLite loopback results are NOT PostgreSQL "
                           "evidence, and no credential was read or guessed)")}

        total = len(CHECKS)
        failed = [x for x in CHECKS if not x["ok"]]
        result["summary"] = {"checks": total, "passed": total - len(failed),
                             "failed": len(failed), "ok": not failed}
        emit("SUMMARY", result["summary"])
        with open(os.path.join(EV, "rag-real-authz-02-acceptance.json"), "w",
                  encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return 0 if not failed else 1
    finally:
        srv.shutdown(); srv.server_close(); th.join(timeout=5)
        if prev_env[0] is None:
            os.environ.pop("V2_LIBRARY_DB", None)
        else:
            os.environ["V2_LIBRARY_DB"] = prev_env[0]
        if prev_env[1] is not None:
            os.environ["V2_RAG_SOURCE"] = prev_env[1]


if __name__ == "__main__":
    sys.exit(main())
