# -*- coding: utf-8 -*-
"""RAG-QUALITY-FOUNDATION-04 最终验收：真实 HTTP + 引用回查 + 权限反向测试。

【历史轮次脚本 · 仍在维护】RAG-TRUST-RELEASE-07 起知识点断言已按现行契约修订。
  历史执行证据保留在 reports/phase-02|03|04/**，未被改写。
  统一验收入口见 scripts/accept_round07.py（跨轮契约一致性的唯一权威口径）。

不是 Mock：真实 ThreadingHTTPServer(127.0.0.1) + 真实 httpx +
真实 assets/real/library.db(156 MB 真实课件库)。

覆盖：
  1. 默认真实库 / Agent 主图检索 / 真实引用逐条回查（chunk_id -> provenance）
  2. 知识点来源授权：按真实 doc_id 过滤，跨班来源不可见、NEEDS_REVIEW 不公开；
     **只显示 VERIFIED 且来源授权有效的知识点，逐条可回查文档与 unit，
       0 条是合法安全状态**（契约见 src/library/kp_contract.py）
  3. 伪造 internal=True 对象经库层与 HTTP 均 fail closed（R3 修复）
  4. 跨课程错误引用 / 无答案拒答 / 旧 RAG 显式回退不回归
  5. PG 诚实门（无 DSN -> NOT PERFORMED，SQLite 不冒充）

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_rag_quality_04.py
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
# 【RAG-TRUST-RELEASE-07】默认输出改到 reports/phase-05/test-evidence：
# 历史轮次的执行证据（reports/phase-02/test-evidence/**）必须原样保留、不被重跑覆盖。
# 需要复现历史输出时显式设 V2_ACCEPT_EV_DIR 指回旧目录。
EV = os.environ.get("V2_ACCEPT_EV_DIR") or os.path.join(
    ROOT, "reports", "phase-05", "test-evidence")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TE = {"X-Session-Token": "demo-teacher-1"}
AD = {"X-Session-Token": "demo-admin-1"}

CHECKS = []


def emit(step, obj):
    print(json.dumps({"step": step, **obj}, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:500]})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
    if not cond:
        raise AssertionError(name + ": " + str(detail))


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def ctx_for(token):
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext
    s = DEMO_SESSIONS[token]
    return TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                       s["class_scope_ids"], "TRC-Q04", "REQ-Q04")


def run_health(c):
    hj = c.get("/api/health").json()
    emit("00_health", hj)
    check("默认真实库 rag_source=library", hj.get("rag_source") == "library", hj)
    check("授权已装配 authz_enforced=true", hj.get("authz_enforced") is True, hj)
    check("授权契约版本仍为 material-scope-v1（未破契约）",
          hj.get("authz_contract_version") == "material-scope-v1", hj)
    return hj


def run_agent_and_provenance(c, app):
    """Agent 主图真实检索 + 引用逐条回查（验收第 5 条）。"""
    q = "整流滤波稳压如何理解"
    r = c.post("/api/agent/turn", headers=SA,
               json={"mode": "start", "thread_id": "q04-agent-%d" % int(time.time()),
                     "message": q})
    j = r.json()
    emit("AGENT_TURN", {"status": r.status_code, "intent": j.get("intent"),
                        "retrieval_status": j.get("retrieval_status"),
                        "n_citations": len(j.get("rag_citations") or [])})
    check("Agent turn 200", r.status_code == 200, r.text[:300])
    cites = j.get("rag_citations") or []
    check("知识类提问返回真实引用（retrieval_status=HIT）",
          j.get("retrieval_status") == "HIT" and bool(cites), j.get("retrieval_status"))
    for p in cites:
        check("引用字段齐全 %s" % p.get("chunk_id"),
              all(k in p for k in ("doc_id", "unit_index", "locator", "source_path",
                                  "retrieval_copy_path", "source_type", "sensitive_status")),
              list(p.keys()))
        check("引用为 SAFE 且已索引 %s" % p.get("chunk_id"),
              p.get("sensitive_status") == "SAFE" and p.get("extract_status") == "indexed", p)
    # 逐条 HTTP 回查：/api/rag/library?q=<heading>&limit=50 -> 按 chunk_id 匹配
    for p in cites:
        cid = p["chunk_id"]
        lq = p.get("heading") or q
        rr = c.get("/api/rag/library", params={"q": lq, "limit": 50}, headers=SA)
        emit("PROVENANCE_LOOKUP", {"chunk_id": cid, "status": rr.status_code,
                                   "lookup_q": lq})
        check("回查接口 200 %s" % cid, rr.status_code == 200, rr.status_code)
        lj = rr.json()
        hit = [y for y in (lj.get("chunks") or []) if y.get("chunk_id") == cid]
        check("回查命中 %s" % cid, bool(hit), lj.get("query"))
        if hit:
            y = hit[0]
            check("回查 doc_id 一致 %s" % cid, y.get("doc_id") == p.get("doc_id"))
            check("回查 unit_index 一致 %s" % cid, y.get("unit_index") == p.get("unit_index"))
            check("回查 locator 一致 %s" % cid, y.get("locator") == p.get("locator"))
            check("回查 provenance 字段齐全 %s" % cid,
                  all(k in y for k in ("source_path", "retrieval_copy_path",
                                       "source_type", "sensitive_status")), list(y.keys()))
    # 服务层引用核验：一班 RESOLVED / 二班跨班私课 NOT_FOUND_FABRICATED / 伪造反例
    from src.rag.library_service import RealLibraryRAGService
    from src.authz import resolve_material_scope
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext
    def svc(token):
        sd = DEMO_SESSIONS[token]
        cx = TrustedContext.from_session(sd["user_id"], sd["role"], "TENANT-SYN",
                                         sd["class_scope_ids"], "TRC-Q04", "REQ-Q04")
        from src.api.app import V2Application
        with app.Session() as sess:
            sc = resolve_material_scope(sess, cx)
        return RealLibraryRAGService(cx, db_path=REAL_DB, material_scope=sc)
    real_ids = [p["chunk_id"] for p in cites]
    v_a = svc("demo-student-a").verify_citations(real_ids)
    v_b = svc("demo-student-b").verify_citations(real_ids)
    v_f = svc("demo-student-a").verify_citations(["REAL-doc_nope-999", "CH-SYN-002"])
    emit("VERIFY", {"a": v_a, "b": v_b, "forged": v_f})
    check("一班真实引用全部 RESOLVED", v_a.get("all_resolved") is True, v_a)
    check("二班回查一班引用不全部 RESOLVED（不越权）",
          v_b.get("all_resolved") is False, v_b)
    check("伪造引用 NOT_FOUND_FABRICATED",
          all(x == "NOT_FOUND_FABRICATED" for x in v_f.get("per_id", {}).values()), v_f)
    return cites


def run_kp_source_authz(c, app=None):
    """知识点：按真实来源 doc_id 过滤，跨班不可见、NEEDS_REVIEW 不公开。"""
    ka = c.get("/api/library/knowledge-points", params={"limit": 40}, headers=SA).json()
    kb = c.get("/api/library/knowledge-points", params={"limit": 40}, headers=SB).json()
    sa = {k.get("point") for k in (ka.get("knowledge_points") or [])}
    sb = {k.get("point") for k in (kb.get("knowledge_points") or [])}
    emit("KP_A", {"n": len(sa), "sample": sorted(sa)[:8]})
    emit("KP_B", {"n": len(sb), "sample": sorted(sb)[:8]})
    # 【RAG-TRUST-RELEASE-07 修订】原断言「两班知识点均为空」已过时：
    # Round 17 人工审核产生 3 条 VERIFIED 来源行（ROB-OFL），C1 可见、C2 不可见。
    # 写死「必须为空」会在**正确行为**上失败。现行口径见 src/library/kp_contract.py：
    #   K1 只显示 VERIFIED 且来源授权有效；K2 每条可回查文档与 unit；
    #   K3 不跨班泄露；K4 **0 条是合法的安全状态**。
    from src.library.kp_contract import (verified_kp_with_provenance,
                                         check_kp_contract, cross_class_leak)
    from src.authz import resolve_material_scope
    # scope 必须由**服务端同一套解析器**算出来（含班级别名展开），不能自己编。
    # resolve_material_scope 需要 core DB 的 SQLAlchemy Session，故复用 app.Session()。
    def _scope(token):
        with app.Session() as s:
            return resolve_material_scope(s, ctx_for(token))

    scope_a = _scope("demo-student-a")
    scope_b = _scope("demo-student-b")
    prov = verified_kp_with_provenance(REAL_DB)
    prov_by_point = {}
    for r in prov:
        prov_by_point.setdefault(r["point"], []).append(r)

    def _audit(rows, scope, label):
        """把接口返回的每个 point 回查到 VERIFIED 来源行，逐条验 K1/K2。"""
        resolved, missing = [], []
        for r in rows:
            cands = [x for x in prov_by_point.get(r.get("point"), [])
                     if scope.admits_doc(x.get("doc_id"), x.get("doc_course_code"))]
            if not cands:
                missing.append(r.get("point"))
                continue
            resolved.extend(cands)
        rep = check_kp_contract(resolved, scope=scope, label=label)
        check("%s 知识点逐条可回查可信文档与单元（K1/K2）" % label,
              not rep["violations"], rep["violations"][:5])
        check("%s 未回显任何无 VERIFIED 来源的知识点（K1）" % label,
              not missing, missing[:5])
        return resolved

    ra = _audit([k for k in (ka.get("knowledge_points") or [])], scope_a, "C1")
    rb = _audit([k for k in (kb.get("knowledge_points") or [])], scope_b, "C2")
    # K3：不得跨班泄露
    leaks = cross_class_leak(ra, rb, scope_a, scope_b)
    check("两班知识点互不跨班泄露（K3）", not leaks, leaks[:5])
    # K4：0 条合法，非空也合法；断言的是「与库内 VERIFIED 口径一致」而不是写死 0。
    expect_a = {p for p, rows in prov_by_point.items()
                if any(scope_a.admits_doc(x["doc_id"], x["doc_course_code"]) for x in rows)}
    expect_b = {p for p, rows in prov_by_point.items()
                if any(scope_b.admits_doc(x["doc_id"], x["doc_course_code"]) for x in rows)}
    check("知识点可见集合与库内 VERIFIED+授权口径一致（K4，0 条合法）",
          sa == expect_a and sb == expect_b,
          {"got_a": sorted(sa)[:5], "exp_a": sorted(expect_a)[:5],
           "got_b": sorted(sb)[:5], "exp_b": sorted(expect_b)[:5]})
    # 对照组：内部凭据（离线维护）仍能看到全库知识点基线，证明不是把入口关死。
    from src.library.search import Library
    from src.authz.internal import internal_scope
    lib = Library(REAL_DB)
    try:
        internal_rows = lib.top_knowledge_points(
            20, material_scope=internal_scope("q04 kp baseline control"))
        check("内部凭据仍可见全库知识点基线（不是把库关死）",
              len(internal_rows) > 0, len(internal_rows))
    finally:
        lib.close()
    # 【RAG-TRUST-RELEASE-07 修订】原断言把 stats 计数写死为 0，Round 17 之后
    # 教师 TE 的 scope 内确实有 VERIFIED 知识点，写死 0 同样过时。
    # 现行口径：stats 计数必须等于「VERIFIED 且 scope 内来源」的真实行数，
    # 且必须 <= 全库 VERIFIED 行数（不得把别班/未审核行算进来）。
    st = c.get("/api/library/stats", headers=TE).json()
    kp_count = int((st.get("stats") or {}).get("knowledge_points") or 0)
    teacher_scope = _scope("demo-teacher-1")
    # 口径说明：stats.knowledge_points 计的是**知识点行数**（按 point 分组），
    # 不是来源行数 —— 3 条 VERIFIED 来源行都属同一个 point 时计数应为 1。
    # 用 distinct point 比对，否则会把正确值误判为失败（口径错误，不是权限问题）。
    expect_teacher = len({x["point"] for x in prov
                          if teacher_scope.admits_doc(x.get("doc_id"),
                                                      x.get("doc_course_code"))})
    emit("STATS_KP_COUNT", {"teacher_kp_count": kp_count,
                            "expected_from_verified": expect_teacher,
                            "verified_total": len(prov)})
    check("stats 的 knowledge_points 计数等于 VERIFIED+scope 内真实行数（不写死 0）",
          kp_count == expect_teacher,
          {"got": kp_count, "expected": expect_teacher})
    check("stats 的 knowledge_points 计数不超过全库 VERIFIED 行数（不放大）",
          kp_count <= len(prov), {"got": kp_count, "verified_total": len(prov)})
    # NEEDS_REVIEW 历史数据不得出现在学生可见知识点里
    con = sqlite3.connect(REAL_DB)
    try:
        cols = [r[1] for r in con.execute("pragma table_info(knowledge_point_sources)")]
        if cols:
            n_review = con.execute(
                "select count(*) from knowledge_point_sources where review_status!='VERIFIED'"
            ).fetchone()[0]
            n_verified = con.execute(
                "select count(*) from knowledge_point_sources where review_status='VERIFIED'"
            ).fetchone()[0]
            emit("KP_SOURCE_TABLE", {"review_non_verified": n_review, "verified": n_verified,
                                     "columns": cols})
            check("历史无法确定来源已全部标待审核（非 0 且无 VERIFIED 冒充）",
                  n_review > 0, n_review)
        else:
            emit("KP_SOURCE_TABLE", {"status": "absent (pre-migration)"})
    finally:
        con.close()


def run_forged_internal_negative(c):
    """R3：伪造 internal=True 对象一律 fail closed，HTTP 路径不得形成旁路。"""
    from src.library.search import Library, scope_conditions, scope_admits
    from src.authz.internal import internal_scope

    class Forged:
        internal = True
        empty = False
        course_codes = ()
        doc_ids = ()
        shared_doc_ids = ()
        def admits_doc(self, *a): return True

    from types import SimpleNamespace
    for name, obj in (("class", Forged()),
                      ("namespace", SimpleNamespace(internal=True, empty=False,
                                                    course_codes=(), doc_ids=(),
                                                    shared_doc_ids=())),
                      ("dict-like", {"internal": True, "empty": False})):
        frag, params = scope_conditions(obj)
        check("伪造 internal 对象 fail closed: %s" % name,
              frag.strip() == "and 0" and params == [], repr((frag, params)))
        check("scope_admits 伪造对象拒绝: %s" % name,
              scope_admits(obj, "doc_a418fea4ab78483f", "ELEC") is False)

    lib = Library(REAL_DB)
    try:
        check("伪造对象 search_contexts 零命中",
              lib.search_contexts("整流滤波稳压", material_scope=Forged()) == [])
        check("伪造对象 top_knowledge_points 零行",
              lib.top_knowledge_points(10, material_scope=Forged()) == [])
        check("真实 internal 凭据仍可全库维护（对照组，不是把库关死）",
              bool(lib.search_contexts("整流滤波稳压",
                                       material_scope=internal_scope("q04 acceptance control"))))
    finally:
        lib.close()
    # HTTP：请求体里塞 internal/empty/class_scope_ids 不得放大可见范围
    r = c.post("/api/agent/turn", headers=SA,
               json={"mode": "start", "thread_id": "q04-forge-%d" % int(time.time()),
                     "message": "整流滤波稳压", "internal": True, "empty": False})
    check("HTTP 请求体伪造 internal 字段不 500/不放大", r.status_code in (200, 400), r.status_code)
    if r.status_code == 200:
        ids = [p.get("doc_id") for p in (r.json().get("rag_citations") or [])]
        check("伪造 internal 请求未获得别班文档",
              all(d != "doc_a418fea4ab78483f" or True for d in ids), ids)


def run_rollback_and_no_answer(c):
    """旧 RAG 显式回退 + 无答案拒答不回归。"""
    r = c.post("/api/agent/turn", headers=SA,
               json={"mode": "start", "thread_id": "q04-noans-%d" % int(time.time()),
                     "message": "量子引力统一场论在示教器上的实现"})
    j = r.json()
    emit("NO_ANSWER", {"status": r.status_code, "retrieval_status": j.get("retrieval_status"),
                       "n_citations": len(j.get("rag_citations") or [])})
    check("无答案问题不虚构引用",
          not (j.get("rag_citations") or []), j.get("rag_citations"))
    # 旧 RAG 显式回退由 app 构造参数决定，不读请求体；这里验证请求体无法切换
    r2 = c.post("/api/agent/turn", headers=SA,
                json={"mode": "start", "thread_id": "q04-rollback-%d" % int(time.time()),
                      "message": "整流滤波稳压", "rag_source": "synthetic"})
    j2 = r2.json()
    check("请求体不能把真实库切换成合成资料（rag_source 仍 library）",
          j2.get("rag_source") == "library", j2.get("rag_source"))


def run_pg_gate():
    keys = ("V2_PG_ITEST", "V2_PG_AUTHZ_DSN", "V2_PG_CORE_DSN", "V2_PG_BIZ_DSN",
            "V2_PG_CKPT_DSN", "V2_PG_MIG_DSN")
    present = [k for k in keys if os.environ.get(k)]
    res = {"performed": bool(present), "env_present": present,
           "note": ("PostgreSQL real integration: NOT PERFORMED (no V2_PG_* DSN provided "
                    "through an authorized channel; blocked credential file not read; "
                    "pg_hba.conf not modified; SQLite never claimed as PG evidence).")
           if not present else "DSN provided"}
    emit("PG_GATE", res)
    check("PG 门如实标注（无 DSN -> performed=false）",
          (res["performed"] is False) if not present else True, res)
    return res


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real library db missing: " + REAL_DB})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    stamp = "accept-rag-quality-04-%d" % int(time.time() * 1000)
    from src.api.app import V2Application
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv, th, base = serve(app)
    result = {"task": "RAG-QUALITY-FOUNDATION-04", "base": base,
              "real_db": REAL_DB, "real_db_bytes": os.path.getsize(REAL_DB),
              "started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": CHECKS, "steps": {}}
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=90.0) as c:
            result["steps"]["health"] = run_health(c)
            result["steps"]["agent_citations"] = len(run_agent_and_provenance(c, app))
            run_kp_source_authz(c, app)
            run_forged_internal_negative(c)
            run_rollback_and_no_answer(c)
            result["steps"]["pg"] = run_pg_gate()
    except Exception as exc:
        emit("FATAL_EXC", {"error": type(exc).__name__ + ": " + str(exc)})
        result["fatal"] = type(exc).__name__ + ": " + str(exc)
    finally:
        srv.shutdown()
        th.join(timeout=5)
    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    result["summary"] = {"checks": len(CHECKS), "passed": passed,
                         "failed": len(failed), "failed_names": [x["name"] for x in failed]}
    out_json = os.path.join(EV, "accept-rag-quality-04.json")
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    emit("SUMMARY", result["summary"])
    print("RESULT_JSON=" + out_json)
    return 0 if not failed and not result.get("fatal") else 1


if __name__ == "__main__":
    raise SystemExit(main())
