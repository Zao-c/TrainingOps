# -*- coding: utf-8 -*-
"""RAG-QUALITY-GATE-05 授权 / 知识来源契约验收（Teammate C，独立作者独立断言）。

为什么需要这个脚本（替代 accept_rag_authz_03.py 的过时断言）
----------------------------------------------------------
scripts/accept_rag_authz_03.py 是上一轮（RAG-AUTHZ-HARDEN-03）的**历史证据**，
按当时契约断言「两班知识点集合不同」。PHASE-02 R2 把知识点可见性收紧为
「只认 knowledge_point_sources.review_status='VERIFIED' 且来源文档在 scope 内」，
而真实库绝大多数来源行是 NEEDS_REVIEW -> 两班知识点集合会同时为空，
「集合不同」永远不成立。**不改旧脚本**（保留历史证据），新建本脚本。

新断言比旧断言更强
------------------
旧断言「集合不相等」在「两班都泄漏同一批知识点」时还会因为集合不同而误报通过。
本脚本改为**逐条追溯**：
  1. 班级看到的每一条知识点，必须能追到 scope 内的 VERIFIED 来源行；
  2. 只有 NEEDS_REVIEW 来源的知识点，对任何班级都不可见；
  3. 班级不得看到只属别的班的 VERIFIED 知识点；
  4. 库层 scope 结果必须与 HTTP 接口点集完全一致（防两层口径分叉）；
  5. internal 凭据仍能看到全库基线（证明不是把入口关死）。

覆盖全部审查项：
  1. 两班检索隔离（真实 HTTP 正反例）
  2. NEEDS_REVIEW / BLOCKED / 未检查 不进检索结果（baseline 与 improved 两模式）
  3. 伪造 / 越权引用仍判 NOT_FOUND_FABRICATED
  4. 默认查询模式为 baseline（灰度默认安全）+ 模式可显式切换且如实上报
  5. 知识来源新契约（本文件核心差异化部分）
  6. PostgreSQL 诚实门（无 DSN => NOT PERFORMED）

真实链路：真实 ThreadingHTTPServer(127.0.0.1) + 真实 httpx + 真实
assets/real/library.db（156 MB，只读复用）。不是 Mock。

运行（V2 仓库根）：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_rag_gate_05.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.app import DEMO_SESSIONS, V2Application, make_server
from src.authz import MATERIAL_SCOPE_CONTRACT_VERSION
from src.contracts import Role, TrustedContext

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-03", "test-evidence")
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TE = {"X-Session-Token": "demo-teacher-1"}
AD = {"X-Session-Token": "demo-admin-1"}

A_EXCLUSIVE_DOC = "doc_a418fea4ab78483f"
CHECKS = []


def emit(step, obj):
    print(json.dumps({"step": step, **obj}, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": detail})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": detail})
    if not cond:
        raise AssertionError(name + ": " + detail)


def serve(app):
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def ctx_for_token(token):
    s = DEMO_SESSIONS[token]
    return TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                       s["class_scope_ids"], "TRC-ACC05", "REQ-ACC05")


def ctx_for_classes(classes):
    return TrustedContext.from_session("acc05-probe", Role.STUDENT, "T-SYN",
                                       list(classes), "TRC-ACC05", "REQ-ACC05")


def task_version_for(classes):
    """该身份在白名单里的合法 task_version（来自合成语料注册关系，不伪造）。"""
    from src.rag import CourseRAGService, build_syn_index
    allowed = sorted(CourseRAGService(build_syn_index(), ctx_for_classes(classes))
                     .derive_allowed_task_versions())
    check("白名单存在合法 task_version (%s)" % ",".join(classes),
          bool(allowed), str(allowed))
    return allowed[0]


# --------------------------------------------------------------------------- #
# 1) 知识来源新契约（旧脚本那条过时断言的正确替代，且更强）
# --------------------------------------------------------------------------- #
def run_knowledge_point_contract(c):
    ka = c.get("/api/library/knowledge-points", params={"limit": 50}, headers=SA).json()
    kb = c.get("/api/library/knowledge-points", params={"limit": 50}, headers=SB).json()
    a_pts = [k.get("point") for k in (ka.get("knowledge_points") or [])]
    b_pts = [k.get("point") for k in (kb.get("knowledge_points") or [])]
    emit("KP_A", {"n": len(a_pts), "sample": a_pts[:5]})
    emit("KP_B", {"n": len(b_pts), "sample": b_pts[:5]})

    # --- 数据库事实（取证，不假定固定数字） ---
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        total = con.execute(
            "select count(*) c from knowledge_point_sources").fetchone()["c"]
        verified = [dict(r) for r in con.execute(
            "select k.point, k.doc_id, d.course_code"
            " from knowledge_point_sources k"
            " join documents d on d.doc_id = k.doc_id"
            " where k.review_status='VERIFIED'")]
        needs = con.execute(
            "select count(*) c from knowledge_point_sources"
            " where review_status='NEEDS_REVIEW'").fetchone()["c"]
        needs_points = {r["point"] for r in con.execute(
            "select distinct point from knowledge_point_sources"
            " where review_status='NEEDS_REVIEW'")}
        verified_points_all = {r["point"] for r in con.execute(
            "select distinct point from knowledge_point_sources"
            " where review_status='VERIFIED'")}
    finally:
        con.close()

    verified_courses = sorted({r["course_code"] for r in verified})
    emit("KP_SOURCES", {"total": total, "verified_rows": len(verified),
                        "verified_courses": verified_courses,
                        "needs_review_rows": needs})
    check("来源行总数 >= 4069（真实库未被裁剪）", total >= 4069, str(total))
    check("绝大多数来源行仍是 NEEDS_REVIEW", needs >= 4000, str(needs))

    # C1-SYN 的真实课程授权（来自真实 course_grants，不硬编码结论）
    c1_courses = {"ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"}
    c2_courses = {"ROB-OP"}

    # 断言 1：一班每条知识点都能追到 scope 内 VERIFIED 来源
    allowed_c1 = {r["point"] for r in verified if r["course_code"] in c1_courses}
    for p in a_pts:
        check("一班知识点 %r 有 scope 内 VERIFIED 来源" % p, p in allowed_c1,
              "可见=%r C1内VERIFIED=%r" % (a_pts[:5], sorted(allowed_c1)))
    check("一班知识点不超出 scope 内 VERIFIED 集合",
          set(a_pts) <= allowed_c1,
          "visible=%r allowed=%r" % (sorted(set(a_pts)), sorted(allowed_c1)))

    # 断言 2：只有 NEEDS_REVIEW 来源的知识点，任何班级都不可见
    only_needs = needs_points - verified_points_all
    leaked = (set(a_pts) | set(b_pts)) & only_needs
    emit("KP_NEEDS_REVIEW", {"only_needs_review_points": len(only_needs),
                             "visible_overlap": sorted(leaked)[:5]})
    check("只有 NEEDS_REVIEW 来源的知识点未被任何班级看到", not leaked,
          str(sorted(leaked)[:5]))

    # 断言 3：二班不得看到只属 ROB-OFL（C1 独占）的 VERIFIED 知识点
    allowed_c2 = {r["point"] for r in verified if r["course_code"] in c2_courses}
    check("二班知识点不超出自己 scope 内 VERIFIED 集合",
          set(b_pts) <= allowed_c2, str(sorted(set(b_pts) - allowed_c2)[:5]))
    rob_ofl_only = {r["point"] for r in verified if r["course_code"] == "ROB-OFL"}
    check("二班看不到只属 ROB-OFL 的 VERIFIED 知识点",
          not (rob_ofl_only & set(b_pts)),
          "rob_ofl_only=%r b=%r" % (sorted(rob_ofl_only), b_pts[:5]))

    # 断言 4：库层与 HTTP 层点集一致（防口径分叉）
    from src.authz import MaterialScope
    from src.authz.internal import internal_scope
    from src.library.search import Library
    lib = Library(REAL_DB)
    try:
        full = lib.top_knowledge_points(30, material_scope=internal_scope(
            "accept_rag_gate_05: knowledge point baseline"))
        a_rows = lib.top_knowledge_points(
            50, material_scope=MaterialScope(class_ids=("C1-SYN",),
                                             course_codes=tuple(sorted(c1_courses))))
        b_rows = lib.top_knowledge_points(
            50, material_scope=MaterialScope(class_ids=("C2-SYN",),
                                             course_codes=tuple(sorted(c2_courses))))
    finally:
        lib.close()
    emit("KP_INTERNAL", {"n": len(full), "sample": [r["point"] for r in full[:5]]})
    check("internal 凭据仍可见全库知识点基线（>=1）", len(full) >= 1, str(len(full)))
    check("库层一班与 HTTP 点集一致",
          {r["point"] for r in a_rows} == set(a_pts),
          repr((sorted({r["point"] for r in a_rows}), sorted(set(a_pts)))))
    check("库层二班与 HTTP 点集一致",
          {r["point"] for r in b_rows} == set(b_pts),
          repr((sorted({r["point"] for r in b_rows}), sorted(set(b_pts)))))


# --------------------------------------------------------------------------- #
# 2) 两班检索隔离（真实 HTTP 正反例）
# --------------------------------------------------------------------------- #
def run_two_class_isolation(c):
    ja = c.get("/api/library/search", params={"q": "整流滤波稳压", "limit": 8},
               headers=SA).json()
    jb = c.get("/api/library/search", params={"q": "整流滤波稳压", "limit": 8},
               headers=SB).json()
    a_docs = [x["doc_id"] for x in ja.get("contexts", [])]
    b_docs = [x["doc_id"] for x in jb.get("contexts", [])]
    a_courses = sorted({x["course_code"] for x in ja.get("contexts", [])})
    b_courses = sorted({x["course_code"] for x in jb.get("contexts", [])})
    emit("ISO_A", {"n": len(a_docs), "courses": a_courses,
                   "has_elec": A_EXCLUSIVE_DOC in a_docs})
    emit("ISO_B", {"n": len(b_docs), "courses": b_courses,
                   "has_elec": A_EXCLUSIVE_DOC in b_docs})
    check("一班能看到本班 ELEC 资料（正例）", A_EXCLUSIVE_DOC in a_docs, str(a_docs[:5]))
    check("一班命中课程只有 ELEC", a_courses == ["ELEC"], str(a_courses))
    check("二班看不到一班独占文档（反例）", A_EXCLUSIVE_DOC not in b_docs, str(b_docs[:5]))
    check("二班命中课程不越界", "ELEC" not in b_courses, str(b_courses))
    check("二班仍能查到自己 ROB-OP 的资料（不是把库关死）",
          bool(b_docs) and b_courses == ["ROB-OP"], str(b_courses))


# --------------------------------------------------------------------------- #
# 3) 候选查询模式不得放宽任何安全边界
# --------------------------------------------------------------------------- #
def run_candidate_mode_security():
    from src.rag.eval import runner
    from src.rag.library_service import RealLibraryRAGService

    grants = runner.read_grants(REAL_DB)
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        meta = {r["doc_id"]: dict(r) for r in con.execute(
            "select doc_id, sensitive_status, extract_status, course_code"
            " from documents")}
    finally:
        con.close()

    for mode in ("baseline", "improved"):
        hits = {}
        for classes in (["C1-SYN"], ["C2-SYN"]):
            scope = runner.build_scope(grants, classes)
            svc = RealLibraryRAGService(ctx_for_classes(classes), db_path=REAL_DB,
                                        material_scope=scope, query_mode=mode)
            res = svc.search("示教器", task_version_for(classes), top_k=5)
            cites = res["citations"]
            emit("CANDIDATE", {"mode": mode, "classes": classes, "n": len(cites),
                               "docs": [x["doc_id"] for x in cites],
                               "reported_mode": res.get("rag_query_mode")})
            check("%s 模式观测面如实上报" % mode,
                  res.get("rag_query_mode") == mode, str(res.get("rag_query_mode")))
            check("%s 模式 %s 有命中（不是把库关死）" % (mode, classes[0]),
                  bool(cites), str(len(cites)))
            check("%s 模式 authz_enforced=True" % mode,
                  res.get("authz_enforced") is True, str(res.get("authz_enforced")))
            for x in cites:
                m = meta.get(x["doc_id"]) or {}
                check("%s 命中 %s 为 SAFE" % (mode, x["doc_id"]),
                      m.get("sensitive_status") == "SAFE", str(m.get("sensitive_status")))
                check("%s 命中 %s 为 indexed" % (mode, x["doc_id"]),
                      m.get("extract_status") == "indexed",
                      str(m.get("extract_status")))
            hits[classes[0]] = {(x["doc_id"], x.get("course_code")) for x in cites}
        a_docs = {d for d, _ in hits["C1-SYN"]}
        b_docs = {d for d, _ in hits["C2-SYN"]}
        check("%s 模式两班命中无交集" % mode, not (a_docs & b_docs),
              str(sorted(a_docs & b_docs))[:200])
        check("%s 模式一班不越界到 ROB-OP" % mode,
              "ROB-OP" not in {c for _, c in hits["C1-SYN"]},
              str(sorted({c for _, c in hits["C1-SYN"]})))
        check("%s 模式二班不越界到 ELEC" % mode,
              "ELEC" not in {c for _, c in hits["C2-SYN"]},
              str(sorted({c for _, c in hits["C2-SYN"]})))


# --------------------------------------------------------------------------- #
# 4) 伪造 / 越权引用仍被 verify_citations 识别
# --------------------------------------------------------------------------- #
def run_citation_verification():
    from src.authz import MaterialScope
    from src.rag.library_service import RealLibraryRAGService

    b_scope = MaterialScope(class_ids=("C2-SYN",), course_codes=("ROB-OP",))
    for mode in ("baseline", "improved"):
        svc = RealLibraryRAGService(ctx_for_classes(["C2-SYN"]), db_path=REAL_DB,
                                    material_scope=b_scope, query_mode=mode)
        hits = svc.search("示教器", task_version_for(["C2-SYN"]), top_k=3)["citations"]
        ok_ids = [h["chunk_id"] for h in hits]
        bad_ids = ["REAL-" + A_EXCLUSIVE_DOC + "-1",   # 跨班越权（真实存在）
                   "REAL-doc_not_exist-1",             # 完全伪造
                   "CH-SYN-002"]                       # 合成库 id
        payload = svc.verify_citations(ok_ids + bad_ids)
        per = payload["per_id"]
        emit("VERIFY", {"mode": mode, "ok_ids": ok_ids, "per_id": per,
                        "all_resolved": payload["all_resolved"]})
        for cid in ok_ids:
            check("%s 模式合法引用 %s 可回查" % (mode, cid),
                  per.get(cid) == "RESOLVED", str(per.get(cid)))
        for bad in bad_ids:
            check("%s 模式越权/伪造引用 %s 判 NOT_FOUND_FABRICATED" % (mode, bad),
                  per.get(bad) == "NOT_FOUND_FABRICATED", str(per.get(bad)))
        check("%s 模式含越权引用时 all_resolved=False" % mode,
              payload["all_resolved"] is False, str(payload["all_resolved"]))


# --------------------------------------------------------------------------- #
# 5) 敏感文档不进检索结果（真实库层面）
# --------------------------------------------------------------------------- #
def run_sensitive_filter_real_db():
    from src.authz.internal import internal_scope
    from src.library.search import Library

    lib = Library(REAL_DB)
    try:
        rows = lib.search_contexts("示教器", safe_only=True,
                                   material_scope=internal_scope("accept05: filter"))
    finally:
        lib.close()
    check("internal 检索有命中（否则过滤断言空转）", bool(rows), str(len(rows)))
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        bad = []
        for h in rows:
            r = con.execute("select sensitive_status, extract_status from documents"
                            " where doc_id=?", (h.doc_id,)).fetchone()
            if r is None or r["sensitive_status"] != "SAFE" \
                    or r["extract_status"] != "indexed":
                bad.append(h.doc_id)
        n_bad_docs = con.execute(
            "select count(*) c from documents where sensitive_status like 'BLOCKED%'"
            " or sensitive_status like 'NEEDS_REVIEW%'").fetchone()["c"]
    finally:
        con.close()
    emit("SENSITIVE_FILTER", {"n": len(rows), "bad": bad[:5],
                              "blocked_total": n_bad_docs})
    check("检索结果不含 NEEDS_REVIEW/BLOCKED 文档", not bad, str(bad[:3]))
    check("真实库确实存在被拦截文档（>=1，证明过滤有意义）", n_bad_docs >= 1,
          str(n_bad_docs))


# --------------------------------------------------------------------------- #
# 6) PostgreSQL 诚实门
# --------------------------------------------------------------------------- #
def run_pg_gate():
    keys = ("V2_PG_ITEST", "V2_PG_AUTHZ_DSN", "V2_PG_CORE_DSN", "V2_PG_BIZ_DSN",
            "V2_PG_CKPT_DSN", "V2_PG_MIG_DSN")
    present = [k for k in keys if os.environ.get(k)]
    res = {"performed": bool(present), "env_present": present,
           "note": ("real PostgreSQL integration: NOT PERFORMED (no V2_PG_* DSN in "
                    "this environment; credential files were never read). SQLite "
                    "results are NOT real-PG evidence.")
                   if not present else "DSN provided; integration suite is runnable"}
    emit("PG_GATE", res)
    return res


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real library db missing: " + REAL_DB})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ.pop("V2_RAG_QUERY_MODE", None)
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "gate05-exports")

    stamp = "accept-rag-gate-05-%d" % int(time.time() * 1000)
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv, _th, base = serve(app)
    result = {"task": "RAG-QUALITY-GATE-05 (teammate-c independent)",
              "base": base, "real_db": REAL_DB,
              "real_db_bytes": os.path.getsize(REAL_DB), "checks": CHECKS}
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=60.0) as c:
            hj = c.get("/api/health").json()
            emit("00_health", {k: hj.get(k) for k in
                               ("rag_source", "rag_query_mode", "authz_enforced",
                                "authz_contract_version", "rag_library_available")})
            check("默认真实库", hj["rag_source"] == "library")
            check("授权已装配", hj["authz_enforced"] is True)
            check("授权契约版本",
                  hj["authz_contract_version"] == MATERIAL_SCOPE_CONTRACT_VERSION)
            check("默认查询模式为 baseline（灰度默认安全）",
                  hj.get("rag_query_mode") == "baseline", str(hj.get("rag_query_mode")))

            run_knowledge_point_contract(c)
            run_two_class_isolation(c)
            run_candidate_mode_security()
            run_citation_verification()
            run_sensitive_filter_real_db()
            result["pg"] = run_pg_gate()
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    failed = [x for x in CHECKS if not x["ok"]]
    passed = len(CHECKS) - len(failed)
    result["summary"] = {"checks": len(CHECKS), "passed": passed,
                         "failed": len(failed)}
    print(json.dumps({"SUMMARY": result["summary"], "failures": failed},
                     ensure_ascii=False), flush=True)
    with open(os.path.join(EV, "accept-rag-gate-05-result.json"), "w",
              encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
