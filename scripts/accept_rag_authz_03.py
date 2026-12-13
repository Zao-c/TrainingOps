# -*- coding: utf-8 -*-
"""RAG-AUTHZ-HARDEN-03 最终验收：授权入口全封堵 + 授权管理 + 权限矩阵，真实 HTTP。

【历史轮次脚本 · 仍在维护】RAG-TRUST-RELEASE-07 起知识点断言已按现行契约修订：
  原「两班知识点集合必须不同」+「两班都必须非空」两条断言互相矛盾且已过时
  （Round 17 后 VERIFIED 仅 3 行 ROB-OFL 来源，C2 为空是正确行为）。
  现行口径见 src/library/kp_contract.py：只显示 VERIFIED 且来源授权有效、
  逐条可回查文档与 unit、不跨班泄露、0 条是合法安全状态。
  统一验收入口见 scripts/accept_round07.py。历史证据未被改写。

不是 Mock：真实 ThreadingHTTPServer（127.0.0.1 回环）+ 真实 httpx +
真实 assets/real/library.db（156 MB 真实课件库）。

覆盖用户验收 6 条：
  1. 两班隔离真实 HTTP 正反例
  2. 敏感清单 / 统计 / 知识点 / 图片 / 下载 / 授权接口的完整权限矩阵（7 入口 x 4 身份）
  3. 新增与撤销授权后实时生效
  4. scope=None 不能导致正式业务路径越权（反向测试）
  5. 真实 PostgreSQL 结果 或 明确未执行原因
  6. 原始 pytest 输出与数量解释（由外层报告承担）

运行（V2 仓库根）：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_rag_authz_03.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.app import DEMO_SESSIONS, V2Application, make_server
from src.authz import MATERIAL_SCOPE_CONTRACT_VERSION, resolve_material_scope
from src.contracts import TrustedContext

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 【RAG-TRUST-RELEASE-07】默认输出改到 reports/phase-05/test-evidence：
# 历史轮次的执行证据（reports/phase-01/test-evidence/**）必须原样保留、不被重跑覆盖。
# 需要复现历史输出时显式设 V2_ACCEPT_EV_DIR 指回旧目录。
EV = os.environ.get("V2_ACCEPT_EV_DIR") or os.path.join(
    ROOT, "reports", "phase-05", "test-evidence")
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TE = {"X-Session-Token": "demo-teacher-1"}
AD = {"X-Session-Token": "demo-admin-1"}

A_EXCLUSIVE_DOC = "doc_a418fea4ab78483f"
SHARED_DOC = "doc_df530d4ea4f229c3"
ASSET_ELEC = "img_fb0d36a022d5cd31"

CHECKS = []


def emit(step, obj):
    print(json.dumps({"step": step, **obj}, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": detail})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": detail})
    if not cond:
        raise AssertionError(name + ": " + detail)


def serve(app):
    import threading
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def ctx_for(token):
    s = DEMO_SESSIONS[token]
    return TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                       s["class_scope_ids"], "TRC-ACC03", "REQ-ACC03")
# --------------------------------------------------------------------------- #
# 权限矩阵：7 入口 x 4 身份。每一格都断言「状态码 + 是否泄漏真实数据」。
# --------------------------------------------------------------------------- #
MATRIX_ENDPOINTS = [
    ("search",      "/api/library/search",   {"q": "示教器", "limit": 5}),
    ("documents",   "/api/library/documents", {"limit": 5}),
    ("asset",       "/api/library/asset",     {"asset_id": ASSET_ELEC}),
    ("image",       "/api/library/image",     {"asset_id": ASSET_ELEC}),
    ("sensitive",   "/api/library/sensitive", {"limit": 5}),
    ("knowledge_points", "/api/library/knowledge-points", {"limit": 10}),
    ("stats",       "/api/library/stats",     {}),
    ("authorization", "/api/library/authorization", {}),
    ("download",    "/api/library/download",  {"name": "nope.pptx"}),
]

#: 期望状态码。403 = 角色不允许；200 = 允许（内容仍可能按 scope 过滤）；404 = 越权/不存在同形。
EXPECT = {
    # endpoint: {token: expected status}
    "search":            {"demo-student-a": 200, "demo-student-b": 200,
                          "demo-teacher-1": 200, "demo-admin-1": 200},
    "documents":         {"demo-student-a": 200, "demo-student-b": 200,
                          "demo-teacher-1": 200, "demo-admin-1": 200},
    # 注意 admin 这一格：admin 的 class_scope_ids 也是 [C1-SYN]，所以它看得到
    # 一班的 ELEC 素材——这**恰恰证明 admin 不是检索旁路**（契约 §1.2）。
    # admin 的特权只有 stats / authorization 两个聚合面，不在资料检索上。
    "asset":             {"demo-student-a": 200, "demo-student-b": 404,
                          "demo-teacher-1": 200, "demo-admin-1": 200},
    "image":             {"demo-student-a": 200, "demo-student-b": 404,
                          "demo-teacher-1": 200, "demo-admin-1": 200},
    "sensitive":         {"demo-student-a": 403, "demo-student-b": 403,
                          "demo-teacher-1": 200, "demo-admin-1": 200},
    "knowledge_points":  {"demo-student-a": 200, "demo-student-b": 200,
                          "demo-teacher-1": 200, "demo-admin-1": 200},
    # teacher 拿的是 **scope 内聚合**（契约 §1.2），不是全库，也不是 403。
    # 断言 200 之后还要单独校验它的数字确实小于 admin 的全库数字（见 run_matrix）。
    "stats":             {"demo-student-a": 403, "demo-student-b": 403,
                          "demo-teacher-1": 200, "demo-admin-1": 200},
    "authorization":     {"demo-student-a": 403, "demo-student-b": 403,
                          "demo-teacher-1": 403, "demo-admin-1": 200},
    # download 刻意让「越权」与「不存在」**同形 404**（否则 404/403 之差就是
    # 存在性探针）。所以这里 4 个身份对同一个不存在的 name 都应是 404，
    # 而不是 403。真正的归属校验由 run_download_ownership 单独证明。
    "download":          {"demo-student-a": 404, "demo-student-b": 404,
                          "demo-teacher-1": 404, "demo-admin-1": 404},
}

#: 聚合类越权时，响应体不得含真实计数/名称（否则 403 本身成了泄漏）。
AGGREGATE_ENDPOINTS = {"sensitive", "knowledge_points", "stats", "authorization"}


def run_matrix(c):
    rows = []
    token_headers = {"demo-student-a": SA, "demo-student-b": SB,
                     "demo-teacher-1": TE, "demo-admin-1": AD}
    for name, path, params in MATRIX_ENDPOINTS:
        for token, hdrs in token_headers.items():
            r = c.get(path, params=params, headers=hdrs)
            want = EXPECT[name][token]
            got = r.status_code
            rows.append({"endpoint": name, "token": token, "status": got,
                         "want": want, "ok": got == want})
            emit("MATRIX", {"endpoint": name, "token": token, "status": got,
                            "want": want, "ok": got == want,
                            "body_head": r.text[:120]})
            check("矩阵 " + name + " x " + token + " = " + str(want),
                  got == want, "got=" + str(got) + " body=" + r.text[:200])
            # 403 时不得回显真实数据
            if got == 403 and name in AGGREGATE_ENDPOINTS:
                body = r.text
                for probe in ("整流", "电子技术", "ROB-OP", "ELEC"):
                    check("403 不泄漏数据 " + name + " " + token + " (" + probe + ")",
                          probe not in body, body[:200])
    return rows
# --------------------------------------------------------------------------- #
# scope=None 反向测试：正式业务路径不得因缺少授权上下文而看到资料。
# --------------------------------------------------------------------------- #
def run_scope_none_negative(app):
    """这批检查直接针对库层，证明「不传 scope」不是放行，而是失败关闭。"""
    from src.authz.internal import internal_scope
    from src.library.search import Library, scope_conditions

    lib = Library(REAL_DB)
    try:
        # 1) 渲染器：None 必须 fail closed
        frag, params = scope_conditions(None)
        check("scope_conditions(None) 渲染为 and 0（失败关闭）",
              frag.strip() == "and 0" and params == [], repr((frag, params)))

        # 2) 各检索入口传 None 必须零结果
        check("search_contexts(None) 零命中",
              lib.search_contexts("整流滤波稳压", material_scope=None) == [])
        check("search_assets(None) 零命中",
              lib.search_assets(material_scope=None) == [])
        check("provenance(None) 为 None",
              lib.provenance(A_EXCLUSIVE_DOC, 1, material_scope=None) is None)
        check("asset(None) 为 None",
              lib.asset(ASSET_ELEC, material_scope=None) is None)
        check("top_knowledge_points(None) 为 0 行",
              lib.top_knowledge_points(10, material_scope=None) == [])

        # 3) 对照组：显式内部凭据仍能看到全库（证明不是把库关死）
        internal = internal_scope("accept_rag_authz_03: negative-test control")
        check("内部凭据仍可读全库（对照组）",
              bool(lib.search_contexts("整流滤波稳压", material_scope=internal)))
    finally:
        lib.close()


# --------------------------------------------------------------------------- #
# 授权新增/撤销实时生效：同一进程内，改表后下一次查询立刻反映。
# --------------------------------------------------------------------------- #
def run_grant_lifecycle(app, c):
    from src.authz.scope import resolve_material_scope
    from src.contracts.identity import TrustedContext

    # operation_id 每次运行唯一：否则同一份验收库上重复执行时会被 operation_replay
    # 判定为「重放」，把 created/removed 变成 False，看起来像功能坏了。
    # （这正是幂等语义正确的表现，但会让验收脚本不可重复执行。）
    run_tag = "ACC03-%d" % int(time.time() * 1000)
    ctx_b = ctx_for("demo-student-b")

    def scope_now():
        with app.Session() as s:
            return resolve_material_scope(s, ctx_b)

    before = scope_now()
    check("撤销前二班不含 ELEC", "ELEC" not in before.course_codes, str(before.course_codes))

    # 用真实 admin 服务授予（不是直接 INSERT，避免绕过业务规则）
    r = c.post("/api/library/authorization/grant", headers=AD, json={
        "class_id": "C2-SYN", "course_code": "ELEC", "operation_id": run_tag + "-G1"})
    emit("GRANT", {"status": r.status_code, "body": r.text[:400]})
    check("admin 授予课程授权 200", r.status_code == 200, r.text[:300])
    granted = r.json()
    check("首次授予 created=True", granted.get("created") is True, str(granted))

    after = scope_now()
    check("授予后二班立即含 ELEC（同进程实时生效）",
          "ELEC" in after.course_codes, str(after.course_codes))

    # 幂等：同一 operation_id 重放
    r2 = c.post("/api/library/authorization/grant", headers=AD, json={
        "class_id": "C2-SYN", "course_code": "ELEC", "operation_id": run_tag + "-G1"})
    check("重复授予幂等 200", r2.status_code == 200, r2.text[:300])
    check("重放不重复创建", r2.json().get("created") is False, r2.text[:300])

    # 学生不能自行授权
    r3 = c.post("/api/library/authorization/grant", headers=SB, json={
        "class_id": "C2-SYN", "course_code": "ELEC"})
    check("学生自行授权被拒 403", r3.status_code == 403, r3.text[:300])

    # 撤销后立即失效
    r4 = c.post("/api/library/authorization/revoke", headers=AD, json={
        "class_id": "C2-SYN", "course_code": "ELEC", "operation_id": run_tag + "-R1"})
    emit("REVOKE", {"status": r4.status_code, "body": r4.text[:400]})
    check("admin 撤销 200", r4.status_code == 200, r4.text[:300])
    check("撤销 removed=True", r4.json().get("removed") is True, r4.text[:300])
    final = scope_now()
    check("撤销后二班立即不含 ELEC（同进程实时生效）",
          "ELEC" not in final.course_codes, str(final.course_codes))

    # 撤销后检索确实看不到一班文档
    j = c.get("/api/library/search", params={"q": "整流滤波稳压", "limit": 5},
              headers=SB).json()
    ids = [x["doc_id"] for x in j.get("contexts", [])]
    check("撤销后二班检索不到一班独占文档", A_EXCLUSIVE_DOC not in ids, str(ids))


# --------------------------------------------------------------------------- #
# 审计：真实变更必须留痕，seed 不留痕。
# --------------------------------------------------------------------------- #
def run_audit_check(app):
    from sqlalchemy import func, select
    from src.persistence.models import AuditRecordRow

    with app.Session() as s:
        n = int(s.execute(select(func.count()).select_from(AuditRecordRow)).scalar_one())
    emit("AUDIT", {"audit_rows": n})
    # 本轮验收做了 grant + revoke(包含重放)，至少 2 条真实审计
    check("真实授权操作留下审计记录（>=2）", n >= 2, "audit_rows=" + str(n))
# --------------------------------------------------------------------------- #
# PG 诚实门：有 DSN 才真跑，没有就明确 NOT PERFORMED（绝不用 SQLite 冒充）。
# --------------------------------------------------------------------------- #
def run_pg_gate():
    env = {k: os.environ.get(k) for k in
           ("V2_PG_ITEST", "V2_PG_AUTHZ_DSN", "V2_PG_CORE_DSN", "V2_PG_BIZ_DSN",
            "V2_PG_CKPT_DSN", "V2_PG_MIG_DSN")}
    present = [k for k, v in env.items() if v]
    res = {"performed": bool(present), "env_present": present,
           "note": ("real PostgreSQL material-authorization integration: NOT PERFORMED "
                    "(no V2_PG_* DSN available in this environment; credentials were never "
                    "provided and the blocked credential file was not read). SQLite results "
                    "are NOT real-PG evidence.")
           if not present else "DSN provided; integration suite is runnable"}
    emit("PG_GATE", res)
    return res


def run_stats_scoped_proof(c):
    t = c.get("/api/library/stats", headers=TE).json()
    a = c.get("/api/library/stats", headers=AD).json()
    emit("STATS_TEACHER", {"documents": t.get("stats", {}).get("documents"),
                           "authz_full_library": t.get("authz_full_library")})
    emit("STATS_ADMIN", {"documents": a.get("stats", {}).get("documents"),
                         "authz_full_library": a.get("authz_full_library")})
    check("teacher stats 显式标注非全库", t.get("authz_full_library") is False,
          str(t.get("authz_full_library")))
    check("admin stats 显式标注全库", a.get("authz_full_library") is True,
          str(a.get("authz_full_library")))
    td = int(t["stats"]["documents"])
    ad = int(a["stats"]["documents"])
    check("teacher 统计严格小于全库（真的按 scope 聚合）", td < ad,
          "teacher=" + str(td) + " admin=" + str(ad))
    check("teacher 统计不为 0（不是把入口关死）", td > 0, str(td))
    # teacher 可以拿到 sources，但**只能是自己 scope 涉及到的根**，不能是全库五个根。
    # 只断言「字段不存在」是错的（字段应该在，值是收敛的），要断言收敛性本身。
    t_roots = {r.get("root_name") for r in (t.get("sources") or [])}
    a_roots = {r.get("root_name") for r in (a.get("sources") or [])}
    emit("STATS_ROOTS", {"teacher": sorted(t_roots), "admin": sorted(a_roots)})
    check("teacher sources 是 admin 的子集（不越界）", t_roots <= a_roots,
          repr((sorted(t_roots), sorted(a_roots))))
    check("teacher sources 少于全库根数（确实收敛）", len(t_roots) < len(a_roots),
          "teacher=" + str(len(t_roots)) + " admin=" + str(len(a_roots)))
    # teacher 的 by_course 也只能覆盖自己有权限的课程
    t_courses = {r.get("course_code") for r in (t.get("by_course") or [])}
    a_courses = {r.get("course_code") for r in (a.get("by_course") or [])}
    check("teacher by_course 是 admin 的子集", t_courses <= a_courses,
          repr((sorted(t_courses), sorted(a_courses))))
# --------------------------------------------------------------------------- #
# 下载归属：越权与不存在必须**逐字节同形**，且真实越权确实被挡住。
# --------------------------------------------------------------------------- #
def run_download_ownership(c, export_dir):
    os.makedirs(export_dir, exist_ok=True)
    # 伪造一个「属于另一个教师」的导出件（用真实 user_hash 规则命名）
    other_ctx = ctx_for("demo-student-b")
    other_name = other_ctx.user_hash() + "-20260101000000-secret.pptx"
    with open(os.path.join(export_dir, other_name), "wb") as fh:
        fh.write(b"PK\x03\x04fake-pptx-of-another-user")

    cross = c.get("/api/library/download", params={"name": other_name}, headers=TE)
    missing = c.get("/api/library/download",
                    params={"name": "deadbeef0000-20260101000000-nope.pptx"}, headers=TE)
    emit("DOWNLOAD_CROSS", {"status": cross.status_code, "body": cross.text[:200]})
    emit("DOWNLOAD_MISSING", {"status": missing.status_code, "body": missing.text[:200]})
    check("教师下载他人导出件被拒（404）", cross.status_code == 404,
          str(cross.status_code))
    # 同形：状态码 + error.code 一致，message 只差调用方自己给的 name
    cj = cross.json()
    mj = missing.json()
    check("越权与不存在 status 同形", cross.status_code == missing.status_code)
    check("越权与不存在 error.code 同形",
          cj.get("error", {}).get("code") == mj.get("error", {}).get("code"),
          repr((cj.get("error"), mj.get("error"))))
    cross_msg = str(cj.get("error", {}).get("message", "")).replace(other_name, "<NAME>")
    miss_msg = str(mj.get("error", {}).get("message", "")).replace(
        "deadbeef0000-20260101000000-nope.pptx", "<NAME>")
    check("越权与不存在 message 同形（归一 name 后逐字一致）",
          cross_msg == miss_msg, repr((cross_msg, miss_msg)))

    # 路径穿越必须仍被挡住（B 加归属前缀时不许改坏）
    trav = c.get("/api/library/download", params={"name": "../../etc/passwd.pptx"},
                 headers=TE)
    emit("DOWNLOAD_TRAVERSAL", {"status": trav.status_code})
    check("路径穿越被拒", trav.status_code in (400, 404), str(trav.status_code))


# --------------------------------------------------------------------------- #
# 两班隔离正反例 + knowledge_points 来源级过滤（用户验收第 1 条与第二节第 4 点）。
# --------------------------------------------------------------------------- #
def run_two_class_isolation(c, app=None):
    A_DOC = "doc_a418fea4ab78483f"
    ja = c.get("/api/library/search", params={"q": "整流滤波稳压", "limit": 8},
               headers=SA).json()
    jb = c.get("/api/library/search", params={"q": "整流滤波稳压", "limit": 8},
               headers=SB).json()
    a_docs = [x["doc_id"] for x in ja.get("contexts", [])]
    b_docs = [x["doc_id"] for x in jb.get("contexts", [])]
    a_courses = sorted({x["course_code"] for x in ja.get("contexts", [])})
    b_courses = sorted({x["course_code"] for x in jb.get("contexts", [])})
    emit("ISO_CLASS_A", {"n": len(a_docs), "courses": a_courses, "has_elec": A_DOC in a_docs})
    emit("ISO_CLASS_B", {"n": len(b_docs), "courses": b_courses, "has_elec": A_DOC in b_docs})
    # 正例：一班能看到自己的 ELEC 资料
    check("一班能看到本班 ELEC 资料（正例）", A_DOC in a_docs, str(a_docs[:5]))
    check("一班命中课程只有 ELEC", a_courses == ["ELEC"], str(a_courses))
    # 反例：二班看不到
    check("二班看不到一班独占文档（反例）", A_DOC not in b_docs, str(b_docs[:5]))
    check("二班命中课程不越界", "ELEC" not in b_courses, str(b_courses))
    check("二班仍能查到自己 ROB-OP 的资料（不是把库关死）",
          bool(b_docs) and b_courses == ["ROB-OP"], str(b_courses))

    # 两班真实授权 scope（与 HTTP 会话 token 同源，不自己编造 class_id）
    # scope 必须由服务端同一套解析器算出来（含班级别名展开），不能自己编；
    # resolve_material_scope 需要 core DB 的 Session，故复用 app.Session()。
    def _scope(token):
        with app.Session() as s:
            return resolve_material_scope(s, ctx_for(token))

    scope_a = _scope("demo-student-a")
    scope_b = _scope("demo-student-b")

    # knowledge_points 来源级过滤：两班知识点集合不应相同
    ka = c.get("/api/library/knowledge-points", params={"limit": 20}, headers=SA).json()
    kb = c.get("/api/library/knowledge-points", params={"limit": 20}, headers=SB).json()
    ka_set = {k.get("point") for k in (ka.get("knowledge_points") or [])}
    kb_set = {k.get("point") for k in (kb.get("knowledge_points") or [])}
    emit("KP_CLASS_A", {"n": len(ka_set), "sample": sorted(ka_set)[:8]})
    emit("KP_CLASS_B", {"n": len(kb_set), "sample": sorted(kb_set)[:8]})
    # 【RAG-TRUST-RELEASE-07 修订】原两条断言已过时且互相矛盾：
    #   「两班集合必须不同」+「两班都必须非空」—— Round 17 后 VERIFIED 只有
    #   ROB-OFL 的 3 行来源，C2 集合为空是**正确行为**，写死非空会误判失败。
    # 现行口径（src/library/kp_contract.py）：K1 只显示 VERIFIED 且来源授权有效；
    # K2 每条可回查文档与 unit；K3 不跨班泄露；K4 0 条是合法安全状态。
    from src.library.kp_contract import (verified_kp_with_provenance,
                                         check_kp_contract, cross_class_leak)
    prov = verified_kp_with_provenance(REAL_DB)
    prov_by_point = {}
    for r in prov:
        prov_by_point.setdefault(r["point"], []).append(r)

    def _resolve(rows, scope, label):
        resolved, missing = [], []
        for r in rows:
            cands = [x for x in prov_by_point.get(r.get("point"), [])
                     if scope.admits_doc(x.get("doc_id"), x.get("doc_course_code"))]
            if not cands:
                missing.append(r.get("point"))
            else:
                resolved.extend(cands)
        rep = check_kp_contract(resolved, scope=scope, label=label)
        check("%s 知识点逐条可回查可信文档与单元（K1/K2）" % label,
              not rep["violations"], rep["violations"][:5])
        check("%s 未回显无 VERIFIED 来源的知识点（K1）" % label,
              not missing, missing[:5])
        return resolved

    ra = _resolve([k for k in (ka.get("knowledge_points") or [])], scope_a, "C1")
    rb = _resolve([k for k in (kb.get("knowledge_points") or [])], scope_b, "C2")
    leaks = cross_class_leak(ra, rb, scope_a, scope_b)
    check("两班知识点互不跨班泄露（K3）", not leaks, leaks[:5])
    # K4：断言「与库内 VERIFIED+授权口径一致」，0 条合法，不再要求非空/不同。
    expect_a = {p for p, rows in prov_by_point.items()
                if any(scope_a.admits_doc(x["doc_id"], x["doc_course_code"]) for x in rows)}
    expect_b = {p for p, rows in prov_by_point.items()
                if any(scope_b.admits_doc(x["doc_id"], x["doc_course_code"]) for x in rows)}
    check("知识点可见集合与库内 VERIFIED+授权口径一致（K4，0 条合法）",
          ka_set == expect_a and kb_set == expect_b,
          {"got_a": sorted(ka_set)[:5], "exp_a": sorted(expect_a)[:5],
           "got_b": sorted(kb_set)[:5], "exp_b": sorted(expect_b)[:5]})
    # 【RAG-TRUST-RELEASE-07 二次修订】原断言「两班集合互不相等或均为空」是上一轮
    # 「两班必须不同」的弱化残留，仍隐含「不同才算过滤生效」的旧口径。C 独立复核指出：
    # 若两班恰好都可见同一集合（例如同一课程被两班共同授权），它会在**正确行为**上失败。
    # 现行口径只认 K4：可见集合必须与库内 VERIFIED+授权口径一致（上面已断言），
    # 0 条合法、两班相同也合法。这里不再额外要求集合差异。


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real library db missing: " + REAL_DB})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "authz03-exports")
    # 每次运行用全新的 core/checkpoint 库：授权是**持久化状态**，
    # 复用同一个 acceptance.db 会让上一轮留下的 grant 影响下一轮的隔离断言
    # （看起来像越权，其实是剧本没重置）。真实库 assets/real/library.db 保持只读复用。
    tag = "accept-rag-authz-03"
    run_stamp = "%s-%d" % (tag, int(time.time() * 1000))
    app = V2Application(os.path.join(EV, run_stamp + ".db"),
                        os.path.join(EV, run_stamp + "-ckpt.db"),
                        os.path.join(EV, run_stamp + "-trace.jsonl"))
    srv, th, base = serve(app)
    result = {"task": "RAG-AUTHZ-HARDEN-03", "base": base, "real_db": REAL_DB,
              "real_db_bytes": os.path.getsize(REAL_DB), "checks": CHECKS, "steps": {}}
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=60.0) as c:
            hj = c.get("/api/health").json()
            emit("00_health", hj)
            result["steps"]["health"] = hj
            check("默认真实库", hj["rag_source"] == "library")
            check("授权已装配", hj["authz_enforced"] is True)
            check("授权契约版本",
                  hj["authz_contract_version"] == MATERIAL_SCOPE_CONTRACT_VERSION)

            result["steps"]["matrix"] = run_matrix(c)
            run_two_class_isolation(c, app)
            run_stats_scoped_proof(c)
            run_download_ownership(c, app.library.export_dir)
            run_scope_none_negative(app)
            run_grant_lifecycle(app, c)
            run_audit_check(app)
            result["steps"]["pg"] = run_pg_gate()
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    result["summary"] = {"checks": len(CHECKS), "passed": passed, "failed": len(failed)}
    print(json.dumps({"SUMMARY": result["summary"],
                      "failures": failed}, ensure_ascii=False), flush=True)
    with open(os.path.join(EV, tag + "-acceptance.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
# --------------------------------------------------------------------------- #
# stats 的「scope 内聚合」必须可证：teacher 的数字要严格小于 admin 的全库数字。
# 只看状态码 200 是证明不了「没有返回全库」的。
# --------------------------------------------------------------------------- #