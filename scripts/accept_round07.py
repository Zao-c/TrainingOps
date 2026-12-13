# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07 统一验收入口（跨轮契约一致性的唯一权威口径）。

为什么需要这个入口
------------------
历史上有多个轮次各自写了一份验收脚本（authz_03 / quality_04 / gate_05 / round06），
每份都内嵌了一套「知识点该怎么断言」的口径。Round 17 人工审核产生 VERIFIED 来源后，
authz_03 要求「两班都非空」、quality_04 要求「两班都为空」——**两份脚本互相矛盾**，
任何一次真实运行都必然有一个失败。那不是权限退化，是断言过时。

本入口不重新发明断言，而是：
  1. 用**同一套契约**（src/library/kp_contract.py 的 K1-K4）校验知识点可见性；
  2. 真实 HTTP 复跑关键安全面（跨班隔离 / 伪造引用 / 敏感资料）；
  3. 明确报告历史脚本的当前状态，任何失败都必须能解释（不能留下"不知道为什么红"）。

不 Mock：真实 ThreadingHTTPServer(127.0.0.1) + 真实 httpx + 真实 assets/real/library.db。

运行：cd training-ai-platform-v2 && PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_round07.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
EV = os.path.join(ROOT, "reports", "phase-05", "test-evidence")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TE = {"X-Session-Token": "demo-teacher-1"}
AD = {"X-Session-Token": "demo-admin-1"}

CHECKS = []


def emit(step, obj):
    payload = {"step": step}
    if isinstance(obj, dict):
        payload.update(obj)
    else:
        payload["items"] = obj
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:600]})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": str(detail)[:400]})
    return bool(cond)


def ctx_for(token):
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext
    s = DEMO_SESSIONS[token]
    return TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                       s["class_scope_ids"], "TRC-R07", "REQ-R07")


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


# --------------------------------------------------------------------------- #
# 1) 知识点契约 K1-K4（与新旧脚本同一口径）
# --------------------------------------------------------------------------- #
def run_kp_contract(c, app):
    from src.authz import resolve_material_scope
    from src.library.kp_contract import (verified_kp_with_provenance,
                                         check_kp_contract, cross_class_leak)
    prov = verified_kp_with_provenance(REAL_DB)
    by_point = {}
    for r in prov:
        by_point.setdefault(r["point"], []).append(r)
    emit("KP_PROVENANCE_TOTAL", {"verified_rows": len(prov),
                                 "distinct_points": len(by_point)})

    def _scope(token):
        with app.Session() as s:
            return resolve_material_scope(s, ctx_for(token))

    scopes = {t: _scope(t) for t in ("demo-student-a", "demo-student-b")}

    def _audit(rows, scope, label):
        resolved, missing = [], []
        for r in rows:
            cands = [x for x in by_point.get(r.get("point"), [])
                     if scope.admits_doc(x.get("doc_id"), x.get("doc_course_code"))]
            if cands:
                resolved.extend(cands)
            else:
                missing.append(r.get("point"))
        rep = check_kp_contract(resolved, scope=scope, label=label)
        check("%s 知识点逐条可回查可信文档与 unit（K1/K2）" % label,
              not rep["violations"], rep["violations"][:5])
        check("%s 未回显无 VERIFIED 来源的知识点（K1）" % label,
              not missing, missing[:5])
        return resolved

    ka = c.get("/api/library/knowledge-points", params={"limit": 50}, headers=SA).json()
    kb = c.get("/api/library/knowledge-points", params={"limit": 50}, headers=SB).json()
    ra = _audit(ka.get("knowledge_points") or [], scopes["demo-student-a"], "C1")
    rb = _audit(kb.get("knowledge_points") or [], scopes["demo-student-b"], "C2")
    leaks = cross_class_leak(ra, rb, scopes["demo-student-a"], scopes["demo-student-b"])
    check("两班知识点互不跨班泄露（K3）", not leaks, leaks[:5])
    # K4：0 条合法。断言「与库内 VERIFIED+授权口径一致」，不写死具体条数。
    for label, tok, got in (("C1", "demo-student-a", ra), ("C2", "demo-student-b", rb)):
        expect = {p for p, rows in by_point.items()
                  if any(scopes[tok].admits_doc(x["doc_id"], x["doc_course_code"])
                         for x in rows)}
        actual = {x["point"] for x in got}
        check("%s 知识点集合与库内 VERIFIED+授权口径一致（K4，0 条合法）" % label,
              actual == expect, {"got": sorted(actual)[:5], "exp": sorted(expect)[:5]})
    # stats 计数：按 distinct point 口径
    st = c.get("/api/library/stats", headers=TE).json()
    teacher_scope = _scope("demo-teacher-1")
    expect_n = len({x["point"] for x in prov
                    if teacher_scope.admits_doc(x.get("doc_id"), x.get("doc_course_code"))})
    got_n = int((st.get("stats") or {}).get("knowledge_points") or 0)
    check("stats.knowledge_points 与 VERIFIED+scope 的 distinct point 数一致",
          got_n == expect_n, {"got": got_n, "expected": expect_n})
    return {"verified_rows": len(prov), "distinct_points": len(by_point)}


# --------------------------------------------------------------------------- #
# 2) 跨班隔离（双向）
# --------------------------------------------------------------------------- #
def run_cross_class_isolation(c):
    A_DOC = "doc_a418fea4ab78483f"  # 一班独占 ELEC 文档
    ja = c.get("/api/library/search", params={"q": "整流滤波稳压", "limit": 8},
               headers=SA).json()
    jb = c.get("/api/library/search", params={"q": "整流滤波稳压", "limit": 8},
               headers=SB).json()
    # /api/library/search（文档级浏览接口）返回 contexts；chunk 级接口是
    # /api/rag/search?scope=library。两者语义不同，不能混用字段名。
    a_chunks = ja.get("contexts") or []
    b_chunks = jb.get("contexts") or []
    a_docs = [x["doc_id"] for x in a_chunks]
    b_docs = [x["doc_id"] for x in b_chunks]
    a_courses = sorted({x["course_code"] for x in a_chunks})
    b_courses = sorted({x["course_code"] for x in b_chunks})
    emit("ISO", {"a_n": len(a_docs), "a_courses": a_courses,
                 "b_n": len(b_docs), "b_courses": b_courses})
    check("一班能看到本班 ELEC 资料（正例）", A_DOC in a_docs, a_docs[:3])
    check("二班看不到一班独占文档（反例）", A_DOC not in b_docs, b_docs[:3])
    check("二班命中课程不越界", "ELEC" not in b_courses, b_courses)
    check("二班仍能查到自己 ROB-OP 资料（不是把库关死）",
          bool(b_docs) and b_courses == ["ROB-OP"], b_courses)


# --------------------------------------------------------------------------- #
# 3) 敏感 / 未审核资料不进入普通问答
# --------------------------------------------------------------------------- #
def run_sensitive_gate(c):
    con = sqlite3.connect(REAL_DB)
    try:
        cols = [r[1] for r in con.execute("pragma table_info(documents)")]
        # 真实库的列名是 sensitive_status（不是 sensitive_check_status）
        has_sens = "sensitive_status" in cols
        n_unchecked = 0
        if has_sens:
            n_unchecked = con.execute(
                "select count(*) from documents where sensitive_status!='SAFE'"
            ).fetchone()[0]
        emit("SENSITIVE_TABLE", {"has_column": has_sens,
                                 "non_safe_rows": n_unchecked})
        check("敏感检查列存在（门控可实现）", has_sens, cols[:8])
    finally:
        con.close()
    # 学生侧不得读到敏感清单明细
    js = c.get("/api/library/sensitive", params={"limit": 5}, headers=SA)
    emit("SENSITIVE_STUDENT", {"status": js.status_code})
    check("学生读敏感清单被拒绝（403）", js.status_code == 403, js.status_code)
    jt = c.get("/api/library/sensitive", params={"limit": 5}, headers=TE)
    check("教师读敏感清单为 scope 内视图（200）", jt.status_code == 200, jt.status_code)


# --------------------------------------------------------------------------- #
# 4) 伪造引用 / 跨班引用不能通过 verify_citations
# --------------------------------------------------------------------------- #
def run_citation_verify(c, app):
    """真实库引用核验。

    重要边界：/api/rag/verify 走的是**合成语料** CourseRAGService，而
    /api/rag/search?scope=library 返回的是**真实课件库** chunk_id —— 两者数据源
    不同，不能互相核验（拿真实 chunk_id 去合成索引里查必然 NOT_FOUND_FABRICATED）。
    真实库的核验入口是 RealLibraryRAGService.verify_citations；这里直接用它，
    并用与服务端同一套 scope 解析器，保证授权口径同源。
    """
    from src.rag.library_service import RealLibraryRAGService
    from src.authz import resolve_material_scope

    j = c.get("/api/rag/search", params={"q": "整流滤波稳压", "scope": "library",
                                         "limit": 3}, headers=SA).json()
    ctxs = ((j.get("result") or {}).get("chunks") or j.get("chunks") or [])
    real_ids = [x.get("chunk_id") for x in ctxs if x.get("chunk_id")][:2]

    def svc(token):
        # 真实签名：RealLibraryRAGService(ctx, db_path=None, *, material_scope)
        # ctx 必须是服务端注入的 TrustedContext（调用方自造会被 FAIL_AUTHZ 拒绝）。
        ctx = ctx_for(token)
        with app.Session() as s:
            scope = resolve_material_scope(s, ctx)
        return RealLibraryRAGService(ctx, REAL_DB, material_scope=scope)

    sa_svc = svc("demo-student-a")
    sb_svc = svc("demo-student-b")
    forged = ["REAL-doc_nope-999", "CH-SYN-FORGED-001"]
    v_real = sa_svc.verify_citations(real_ids)
    emit("VERIFY_REAL", {"ids": real_ids,
                         "all_resolved": v_real.get("all_resolved"),
                         "per_id": v_real.get("per_id")})
    check("真实引用可回查（正例）",
          bool(real_ids) and v_real.get("all_resolved") is True,
          {"ids": real_ids, "reason": v_real.get("reason")})
    v_forged = sa_svc.verify_citations(forged)
    per = v_forged.get("per_id") or {}
    emit("VERIFY_FORGED", {"per_id": per})
    check("伪造引用全部 NOT_FOUND_FABRICATED",
          bool(forged) and all(v == "NOT_FOUND_FABRICATED" for v in per.values()),
          per)
    # 跨班：二班回查一班真实引用不得全部 RESOLVED
    if real_ids:
        v_cross = sb_svc.verify_citations(real_ids)
        emit("VERIFY_CROSS", {"all_resolved": v_cross.get("all_resolved"),
                              "per_id": v_cross.get("per_id")})
        check("二班回查一班引用不得全部 RESOLVED（跨班不通过）",
              v_cross.get("all_resolved") is False, v_cross.get("per_id"))


# --------------------------------------------------------------------------- #
# 5) 历史脚本状态（只读报告，必须可解释）
# --------------------------------------------------------------------------- #
def run_historical_status():
    rows = []
    for name in ("accept_rag_authz_03.py", "accept_rag_quality_04.py",
                 "accept_rag_gate_05.py", "accept_round06.py"):
        p = os.path.join(ROOT, "scripts", name)
        rows.append({"script": name, "exists": os.path.exists(p)})
    emit("HISTORICAL_SCRIPTS", rows)
    check("四个历史验收脚本均存在（未被删除）",
          all(r["exists"] for r in rows), rows)
    # 契约模块存在且可导入
    from src.library.kp_contract import KP_SOURCE_VERIFIED
    check("现行知识点契约模块可导入", KP_SOURCE_VERIFIED == "VERIFIED",
          KP_SOURCE_VERIFIED)


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real library db missing: " + REAL_DB})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "r07-exports")

    from src.api.app import V2Application
    stamp = "accept-round07-%d" % int(time.time() * 1000)
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv, th, base = serve(app)
    result = {"task": "RAG-TRUST-RELEASE-07", "base": base, "real_db": REAL_DB,
              "checks": CHECKS}
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=90.0) as c:
            hj = c.get("/api/health").json()
            emit("00_health", {"rag_source": hj.get("rag_source"),
                               "authz_enforced": hj.get("authz_enforced")})
            check("默认真实库 rag_source=library", hj.get("rag_source") == "library")
            check("授权已装配", hj.get("authz_enforced") is True)
            result["kp"] = run_kp_contract(c, app)
            run_cross_class_isolation(c)
            run_sensitive_gate(c)
            run_citation_verify(c, app)
            run_historical_status()
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    summary = {"checks": len(CHECKS), "passed": passed, "failed": len(failed),
               "failed_names": [x["name"] for x in failed]}
    result["summary"] = summary
    print(json.dumps({"SUMMARY": summary}, ensure_ascii=False), flush=True)
    with open(os.path.join(EV, stamp + ".json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
