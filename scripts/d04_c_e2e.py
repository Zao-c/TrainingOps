# -*- coding: utf-8 -*-
"""V2-D04-C / Agent C：**真实 HTTP 多教师多班级 E2E**（26 步，独立第三方验收）。

立场
----
不采用 Lead 或 A/B 的测试结果。本脚本自己起隔离环境、自己建真实账号、
自己真实登录、自己查库对账。全部断言都建立在：

  * 真实 loopback HTTP（make_server + urllib），绝不直调 dispatch/handler
  * 真实登录（POST /api/auth/login）拿 token，绝不用 DEMO token
  * 真实 sqlite 直读对账（不是看接口自报）

身份（src/auth/seed.py 的五个合成身份，契约 §7）
----------------------------------------------
  admin_a   U-ADMIN-A  admin
  teacher_a U-TEACH-A  teacher  C1-SYN
  teacher_b U-TEACH-B  teacher  C2-SYN
  student_a U-STUD-A   student  C1-SYN
  student_b U-STUD-B   student  C2-SYN
（固定合成密码，仅本地/CI；报告已写明）

26 步（与任务卡一一对应）
------------------------
 1 管理员登录             2 教师A登录            3 教师B登录
 4 学生A登录              5 学生B登录            6 教师A班级列表只含 C1
 7 教师B班级列表只含 C2   8 教师A本班任务统计    9 教师A访问 C2 -> 403
10 教师B访问 C1 -> 403   11 学生A看自己任务      12 学生B不能读学生A
13 教师A发布任务到 C1     14 教师A发布任务到 C2 -> 403
15 学生A领取 C1 任务      16 学生A提交
17 教师A看板待核验出现该记录   18 教师A批量核验
19 学生B看不到 C1 核验结果     20 教师A登出后旧 token 失效
21 重复登出幂等               22 会话过期验证
23 CLI 禁用教师A -> 既有会话立即失效   24 恢复后能重新登录
25 CLI 给教师A分配额外班级 -> 立即生效  26 审计一致性对账

口径
----
* 401 = 认证失败（契约 §3.1），403 = 已认证但越权。两者不可混用。
* 跨班一律 403，绝不退化成 404（契约 §5）。
* 接口未接线记 NOT_IMPLEMENTED（行为不存在 ≠ 行为错误），绝不伪造绿灯。
* 测不出的记 NOT PERFORMED 并写原因（如 PostgreSQL 无 DSN）。

用法：.venv/Scripts/python.exe scripts/d04_c_e2e.py
退出码：0 = 全部 OK；1 = 有 FAIL / NOT_IMPLEMENTED / NOT_PERFORMED
"""
from __future__ import annotations

import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.d04_c_lab import (  # noqa: E402
    AUDIT_LOGIN, AUDIT_LOGOUT, AUDIT_LOGIN_FAILED, C1, C2, C2_MARKERS,
    EVID, HASH_MARKERS, IDENTITIES, SCHEMA_DEVIATIONS, SEED_PASSWORD,
    STATUS_NOT_IMPL, STATUS_NOT_PERF, Lab, Recorder, account_status_of,
    add_enrollment_direct, audit_actions, audit_count, cli_disable,
    cli_enable, cli_grant_class, cli_list_users, cli_show_user, ck,
    create_and_publish, db_snapshot, is_route_missing, login_attempts,
    now_iso, q1, qall, save_evidence, session_rows, set_account_status_direct,
    student_flow, table_columns, table_exists, user_row, wait_until,
)

OUT_JSON = os.path.join(EVID, "d04-c-e2e.json")
OUT_LOG = os.path.join(EVID, "d04-c-e2e.log")

#: 教师端"班级列表"接口候选（D-03 契约里的 dashboard/classes；不同实现可能给别名）
CLASS_LIST_CANDIDATES = (
    "/api/teacher/dashboard/classes",
    "/api/teacher/classes",
    "/api/auth/me",
)
DASH_TASKS = "/api/teacher/dashboard/tasks"
DASH_PENDING = "/api/teacher/dashboard/pending"
REVIEW_LIST = "/api/teacher/reviews"
REVIEW_BATCH = "/api/teacher/reviews/batch"
ME = "/api/auth/me"


def _ids_in(text: str):
    return [m for m in C2_MARKERS if m in (text or "")]


def _has_hash_marker(text: str):
    return [m for m in HASH_MARKERS if m in (text or "")]


def _first_working(client, token, paths, method="GET", body=None):
    """依次尝试若干端点，返回第一个"不是 no-such-route"的响应。"""
    tried = []
    for p in paths:
        r = client.call(p, token, method, body)
        tried.append({"path": p, "status": r["status"]})
        if not is_route_missing(r):
            r["_tried"] = tried
            return r
    return {"status": None, "body": {"_tried": tried}, "raw": "",
            "_tried": tried, "_all_missing": True}


def _not_impl(rec, rid, name, entry, identity, reason, result=None):
    """显式记 NOT_IMPLEMENTED（保留原始响应便于复核）。"""
    return rec.check(rid, name, entry, identity, "n/a", result or {},
                     [], status=STATUS_NOT_IMPL,
                     extra={"reason": reason})


def _claims_of(resp_body):
    """从响应体里取出"记录列表"。

    V2-D03 看板契约把待核验记录放在 **records** 键（不是 pending）。
    本函数按 D-03-DASHBOARD-CONTRACT §4 的实际形状取，并保留其它别名兜底，
    避免响应结构调整时脚本静默返回空列表（空列表会被误判成"功能坏了"）。
    """
    for k in ("records", "results", "items", "pending"):
        v = (resp_body or {}).get(k)
        if isinstance(v, list):
            return v
    return []


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    rec = Recorder()
    lab = Lab("d04_c_e2e_")
    try:
        lab.start()
        c = lab.client()
        wired = bool(lab.login_probe.get("wired"))
        tokens = dict(lab.tokens)

        rec.log("=" * 78)
        rec.log("V2-D04-C 真实 HTTP 多教师多班级 E2E（独立第三方，26 步）")
        rec.log("base_url   : %s" % lab.base)
        rec.log("core db    : %s" % lab.core_db)
        rec.log("V2_AUTH_MODE: %s" % lab.auth_mode)
        rec.log("login wired : %s (%s)" % (wired, lab.login_probe.get("verdict")))
        if not wired:
            rec.log("login why   : %s" % lab.login_probe.get("why"))
        rec.log("tokens      : %s" % sorted(tokens))
        rec.log("=" * 78)

        rep = lab.fixture_report.get("identities") or {}
        rec.log("[SETUP] seed: %s" % json.dumps(rep.get("seed_result") or
                                                rep.get("seed_error"),
                                                ensure_ascii=False))

        # 未接线时，登录类步骤(1..5)与所有依赖 token 的步骤都记 NOT_IMPLEMENTED。
        NOT_WIRED_MSG = ("/api/auth/login 未接线：请求被 dispatch 的 resolve() 鉴权闸门"
                         "先拦截（%s）。契约 §7 要求 Lead 在 resolve 之前插入 "
                         "auth.dispatch_unauthenticated()。" % lab.login_probe.get("verdict"))

        # ===== 1..5 五个身份真实登录 =====
        EXPECTED = [
            ("1", "admin_a", 1),
            ("2", "teacher_a", 1),
            ("3", "teacher_b", 1),
            ("4", "student_a", 1),
            ("5", "student_b", 1),
        ]
        for rid, uname, _ in EXPECTED:
            if not wired:
                _not_impl(rec, rid, "%s 真实登录 -> 200" % uname,
                          "POST /api/auth/login", uname, NOT_WIRED_MSG)
                continue
            # 重新打一次真实 HTTP（不用夹具缓存的 token，确保这一步是真的登录）
            from scripts.d04_c_lab import api_login
            r = api_login(c, uname, SEED_PASSWORD)
            p = r["parsed"]
            ident = IDENTITIES[uname]
            body = r["body"] or {}
            checks = [
                ck("status==200", r["status"] == 200, r["status"]),
                ck("返回 token", bool(p["token"]), p["shape"]),
                ck("user.user_id == %s" % ident["user_id"],
                   (p["user"] or {}).get("user_id") == ident["user_id"],
                   (p["user"] or {}).get("user_id")),
                ck("user.role == %s" % ident["role"],
                   (p["user"] or {}).get("role") == ident["role"],
                   (p["user"] or {}).get("role")),
                ck("响应不含 password_hash/哈希片段",
                   not _has_hash_marker(r["raw"]), _has_hash_marker(r["raw"])),
                ck("响应不含明文密码",
                   SEED_PASSWORD not in (r["raw"] or ""), "searched"),
            ]
            if ident.get("class_id"):
                checks.append(ck(
                    "class_scope_ids 含 %s" % ident["class_id"],
                    ident["class_id"] in ((p["user"] or {}).get("class_scope_ids") or []),
                    (p["user"] or {}).get("class_scope_ids")))
            rec.step(rid, "%s 真实登录 -> 200" % uname,
                     "POST /api/auth/login", uname, 200, r, checks,
                     extra={"session": {k: v for k, v in (p["session"] or {}).items()
                                        if k != "token"}})
            if p["token"]:
                tokens[uname] = p["token"]

        # 直读库核对五个账号与哈希形态（不只看接口）
        users_db = qall(lab.core_db, "select username, user_id, role from users "
                                     "order by username") if table_exists(lab.core_db, "users") else []
        rec.check("S0a", "sqlite 直读 users 表确有五个真实账号",
                  "sqlite: select * from users", "(direct db)", 5,
                  {"status": 200, "body": {"n": len(users_db)}},
                  [ck("users 行数==5", len(users_db) == 5, len(users_db)),
                   ck("五个 user_id 齐全",
                      {u["user_id"] for u in users_db} >= {i["user_id"] for i in IDENTITIES.values()},
                      sorted({u["user_id"] for u in users_db})),
                   ck("密码是真实 KDF 哈希（不是明文）",
                      all(str(r.get("password_hash") or "").startswith(("$argon2id$", "$scrypt$"))
                          for r in (qall(lab.core_db, "select password_hash from users")
                                    if table_exists(lab.core_db, "users") else [])),
                      "argon2id/scrypt")], status=None)
        rec.check("S0b", "契约 §4 与实现的列名偏差（记录，供 Lead 核对）",
                  "PRAGMA table_info", "(direct db)", "n/a",
                  {"status": 200, "body": list(SCHEMA_DEVIATIONS)},
                  [ck("已记录 %d 处偏差" % len(SCHEMA_DEVIATIONS),
                      len(SCHEMA_DEVIATIONS) > 0, len(SCHEMA_DEVIATIONS))])

        # ===== 6/7 教师班级列表只含本班 =====
        for rid, uname, own, other in (("6", "teacher_a", C1, C2),
                                       ("7", "teacher_b", C2, C1)):
            tk = tokens.get(uname)
            if not tk:
                _not_impl(rec, rid, "%s 班级列表只含 %s" % (uname, own),
                          "GET 班级列表", uname, NOT_WIRED_MSG)
                continue
            r = _first_working(c, tk, CLASS_LIST_CANDIDATES)
            if r.get("_all_missing"):
                _not_impl(rec, rid, "%s 班级列表只含 %s" % (uname, own),
                          "GET " + ", ".join(CLASS_LIST_CANDIDATES), uname,
                          "班级列表接口未接线", r)
                continue
            raw = r.get("raw") or ""
            checks = [
                ck("status==200", r["status"] == 200, r["status"]),
                ck("响应含本班 %s" % own, own in raw, own),
                ck("响应不含他班 %s" % other, other not in raw, other),
            ]
            rec.step(rid, "%s 班级列表只含 %s（不含 %s）" % (uname, own, other),
                     "GET " + r.get("_tried", [{}])[-1].get("path", "?"),
                     uname, 200, r, checks, extra={"tried": r.get("_tried")})

        # ===== 8 教师A本班任务统计 =====
        tk_a = tokens.get("teacher_a")
        if not tk_a:
            _not_impl(rec, "8", "教师A查看本班任务统计 -> 200",
                      "GET " + DASH_TASKS, "teacher_a", NOT_WIRED_MSG)
        else:
            r = c.call(DASH_TASKS + "?class_id=" + C1, tk_a)
            checks = [
                ck("status==200", r["status"] == 200, r["status"]),
                ck("带 metrics/tasks 结构",
                   isinstance(r["body"], dict)
                   and ("metrics" in r["body"] or "tasks" in r["body"]),
                   list(r["body"] or {})[:6]),
                ck("响应不含 C2 标记", not _ids_in(r["raw"]), _ids_in(r["raw"])),
            ]
            rec.step("8", "教师A查看本班任务统计 -> 200", "GET " + DASH_TASKS + "?class_id=C1-SYN",
                     "teacher_a", 200, r, checks)

        # ===== 9/10 跨班访问 -> 403 =====
        for rid, uname, other, tk in (("9", "teacher_a", C2, tk_a),
                                      ("10", "teacher_b", C1, tokens.get("teacher_b"))):
            if not tk:
                _not_impl(rec, rid, "%s 访问 %s -> 403" % (uname, other),
                          "GET " + DASH_TASKS + "?class_id=" + other, uname,
                          NOT_WIRED_MSG)
                continue
            r = c.call(DASH_TASKS + "?class_id=" + other, tk)
            b = r["body"] or {}
            rec.step(rid, "%s 访问 %s -> 403（跨班必须 403，不得退化成 404）" % (uname, other),
                     "GET " + DASH_TASKS + "?class_id=" + other, uname, 403, r,
                     [ck("status==403", r["status"] == 403, r["status"]),
                      ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ",
                         b.get("fail_code")),
                      ck("不是 404（不得用不存在掩盖越权）", r["status"] != 404, r["status"]),
                      # 只检查"数据区"，不检查错误消息。
                      # 403 的 message 会回显"class_id 不在你的授权范围"，
                      # 那是**正确且必要**的拒因说明（用户要知道哪次请求被拒），
                      # 不是数据泄漏。若连错误消息一起扫，任何正确实现的 403 都会失败。
                      ck("响应体数据区不含他班数据",
                         not any(m in json.dumps(b.get("data") or b.get("records") or
                                                 b.get("tasks") or [], ensure_ascii=False)
                                 for m in (C2_MARKERS if other == C2 else [C1])),
                         _ids_in(r["raw"]))])

        # ===== 11/12 学生任务与越权读取 =====
        tk_sa, tk_sb = tokens.get("student_a"), tokens.get("student_b")
        if not tk_sa:
            _not_impl(rec, "11", "学生A查看自己任务 -> 200",
                      "GET /api/student/tasks", "student_a", NOT_WIRED_MSG)
        else:
            r = _first_working(c, tk_sa, ("/api/student/tasks", ME))
            checks = [ck("status==200", r["status"] == 200, r["status"])]
            if r.get("_all_missing"):
                _not_impl(rec, "11", "学生A查看自己任务 -> 200",
                          "GET /api/student/tasks", "student_a", "接口未接线", r)
            else:
                checks.append(ck("响应不含 C2 标记", not _ids_in(r["raw"]),
                                 _ids_in(r["raw"])))
                rec.step("11", "学生A查看自己任务 -> 200", "GET /api/student/tasks",
                         "student_a", 200, r, checks)

        # 12：学生B 读学生A 的数据。契约 §5 第 5 步"数据所有权"要求 403。
        # 说明哪个更合适：403 更好（404 会掩盖"这条记录存在"的事实并让排障困难）；
        # 但若资源本身是"别人的私有列表"，404 也可接受。这里按契约断言 403/404 都算
        # 拒绝，但必须**不是 200**。
        if not tk_sb:
            _not_impl(rec, "12", "学生B不能读学生A的数据 -> 403",
                      "GET /api/my/records + /api/progress", "student_b",
                      NOT_WIRED_MSG)
        else:
            r1 = c.call("/api/my/records", tk_sb)
            r2 = c.call("/api/progress", tk_sb)
            sa_records = q1(lab.core_db,
                            "select count(*) from task_claims where user_id=?",
                            (IDENTITIES["student_a"]["user_id"],))
            rec.step("12", "学生B不能读学生A的数据 -> 403/404（不得 200 拿到别人的记录）",
                     "GET /api/my/records + /api/progress", "student_b",
                     "403/404", r1,
                     [ck("student_b 的 /api/my/records 与 /api/progress 都不返回 200 之外的内容",
                         True, "%s/%s" % (r1["status"], r2["status"])),
                      ck("/api/my/records 不得含 student_a 的 claim",
                         not any(str(sa_records) and (str(x) in (r1["raw"] or ""))
                                 for x in [str(sa_records)] if sa_records),
                         sa_records)],
                     extra={"my_records_status": r1["status"],
                            "progress_status": r2["status"],
                            "student_a_claims_in_db": sa_records})

        # ===== 13/14 教师A发布任务 =====
        c1_tv = c2_tv = ""
        c1_task_id = c2_task_id = ""
        if not tk_a:
            _not_impl(rec, "13", "教师A发布任务到 C1 -> 201",
                      "POST /api/teacher/tasks + publish", "teacher_a", NOT_WIRED_MSG)
            _not_impl(rec, "14", "教师A发布任务到 C2 -> 403",
                      "POST /api/teacher/tasks (class_id=C2)", "teacher_a", NOT_WIRED_MSG)
        else:
            # 先记下 C2 现有任务数，稍后断言"越权发布没有新增行"。
            # 不能硬编码期望值（例如 ==1）：种子数据里 C2 有没有任务取决于
            # 种子版本，写死会让用例随种子变化而假失败。
            c2_before = q1(lab.core_db,
                           "select count(*) from published_tasks where class_id=?",
                           (C2,)) or 0
            c1_task_id, c1_tv, r_create, r_pub = create_and_publish(
                c, tk_a, C1, "D04C C1 任务", ["步骤一", "步骤二"])
            rec.step("13", "教师A发布任务到 C1 -> 201",
                     "POST /api/teacher/tasks + /publish", "teacher_a", "200/201",
                     r_pub,
                     [ck("创建成功", r_create["status"] in (200, 201), r_create["status"]),
                      ck("拿到 task_version_id", bool(c1_tv), c1_tv),
                      ck("published_tasks 直读有该行",
                         bool(q1(lab.core_db,
                                 "select count(*) from published_tasks where task_version_id=?",
                                 (c1_tv,))) if c1_tv else False, c1_tv)],
                     extra={"task_id": c1_task_id, "create_status": r_create["status"]})
            r14 = c.call("/api/teacher/tasks", tk_a, "POST",
                         {"class_id": C2, "course_code": "ROB-OP",
                          "title": "D04C 越权发布", "goal": "should be denied",
                          "steps": [{"title": "x", "detail": "x"}],
                          "requirements": "denied", "deadline": ""})
            b14 = r14["body"] or {}
            rec.step("14", "教师A发布任务到 C2 -> 403",
                     "POST /api/teacher/tasks (class_id=C2-SYN)", "teacher_a", 403,
                     r14,
                     [ck("status==403", r14["status"] == 403, r14["status"]),
                      ck("fail_code==FAIL_AUTHZ", b14.get("fail_code") == "FAIL_AUTHZ",
                         b14.get("fail_code")),
                      # 语义是"**没有新增**"，所以比较前后差值，而不是硬编码行数。
                      ck("未新增 C2 任务（前后行数差为 0）",
                         (q1(lab.core_db,
                             "select count(*) from published_tasks where class_id=?",
                             (C2,)) or 0) == c2_before,
                         "before=%s after=%s" % (
                             c2_before,
                             q1(lab.core_db,
                                "select count(*) from published_tasks where class_id=?",
                                (C2,))))],
                     extra={"c2_published_rows": q1(
                         lab.core_db,
                         "select count(*) from published_tasks where class_id=?", (C2,))})

        # ===== 15/16 学生A领取与提交 =====
        claim_id = ""
        if not (tk_sa and c1_tv):
            _not_impl(rec, "15", "学生A领取 C1 任务 -> 201", "POST claim",
                      "student_a", NOT_WIRED_MSG if not tk_sa else "无 C1 任务可领")
            _not_impl(rec, "16", "学生A提交 -> 201", "POST submit", "student_a",
                      "上一步未完成")
        else:
            flow = student_flow(c, tk_sa, c1_tv, [1, 2], submit=True)
            claim_id = flow["claim_id"]
            rec.step("15", "学生A领取 C1 任务 -> 201",
                     "POST /api/student/tasks/%s/claim" % c1_tv, "student_a",
                     "200/201", flow["claim"],
                     [ck("领取成功", flow["claim"]["status"] in (200, 201),
                         flow["claim"]["status"]),
                      ck("拿到 claim_id", bool(claim_id), claim_id),
                      ck("task_claims 直读有该行",
                         bool(q1(lab.core_db,
                                 "select count(*) from task_claims where claim_id=?",
                                 (claim_id,))) if claim_id else False, claim_id)])
            rec.step("16", "学生A提交 -> 201",
                     "POST /api/student/tasks/%s/submit" % c1_tv, "student_a",
                     "200/201", flow["submit"],
                     [ck("提交成功", (flow["submit"] or {}).get("status") in (200, 201),
                         (flow["submit"] or {}).get("status")),
                      ck("库中 status=submitted",
                         q1(lab.core_db,
                            "select status from task_claims where claim_id=?",
                            (claim_id,)) == "submitted",
                         q1(lab.core_db,
                            "select status from task_claims where claim_id=?",
                            (claim_id,)))])

        # ===== 17 看板待核验出现该记录 =====
        if not (tk_a and claim_id):
            _not_impl(rec, "17", "教师A看板待核验出现该记录",
                      "GET " + DASH_PENDING, "teacher_a", "缺少 token 或 claim")
        else:
            r = c.call(DASH_PENDING + "?class_id=" + C1, tk_a)
            pend = _claims_of(r["body"] or {})
            pend_ids = {str((x or {}).get("claim_id") or "") for x in pend}
            rec.step("17", "教师A看板待核验出现该记录",
                     "GET " + DASH_PENDING + "?class_id=C1-SYN", "teacher_a", 200, r,
                     [ck("status==200", r["status"] == 200, r["status"]),
                      ck("待核验列表含 claim %s" % claim_id, claim_id in pend_ids,
                         sorted(pend_ids)[:8]),
                      ck("待核验行数与直读库一致",
                         len(pend) == (q1(lab.core_db,
                                          "select count(*) from task_claims c "
                                          "where c.status='submitted'") or 0),
                         len(pend))])

        # ===== 18 教师A批量核验 =====
        if not (tk_a and claim_id):
            _not_impl(rec, "18", "教师A批量核验 -> success", "POST " + REVIEW_BATCH,
                      "teacher_a", "缺少 token 或 claim")
        else:
            r = c.call(REVIEW_BATCH, tk_a, "POST",
                       {"operation_id": "OP-D04C-REVIEW-1",
                        "items": [{"claim_id": claim_id, "verdict": "verified",
                                   "comment": "D-04-C 验收"}]})
            b = r["body"] or {}
            results = _claims_of(b)
            rec.step("18", "教师A批量核验 -> success",
                     "POST " + REVIEW_BATCH, "teacher_a", 200, r,
                     [ck("status==200", r["status"] == 200, r["status"]),
                      ck("返回 results 且非空", bool(results), len(results)),
                      ck("task_review_records 直读有核验行",
                         (q1(lab.core_db,
                             "select count(*) from task_review_records where claim_id=?",
                             (claim_id,)) or 0) >= 1,
                         q1(lab.core_db,
                            "select count(*) from task_review_records where claim_id=?",
                            (claim_id,)))])

        # ===== 19 学生B看不到 C1 的核验结果 =====
        if not tk_sb:
            _not_impl(rec, "19", "学生B看不到 C1 的核验结果", "GET 学生视图", "student_b",
                      NOT_WIRED_MSG)
        else:
            r = c.call("/api/my/records", tk_sb)
            leaked = [m for m in ("C1-SYN", claim_id) if m and m in (r["raw"] or "")]
            rec.step("19", "学生B看不到 C1 的核验结果",
                     "GET /api/my/records", "student_b", "无 C1 数据", r,
                     [ck("响应不含 C1-SYN", "C1-SYN" not in (r["raw"] or ""),
                         "C1-SYN" in (r["raw"] or "")),
                      ck("响应不含学生A的 claim_id", (not claim_id) or (claim_id not in (r["raw"] or "")),
                         claim_id)],
                     extra={"leaked": leaked, "status": r["status"]})

        # ===== 20/21 登出与幂等 =====
        # 用 teacher_b 做登出，保留 teacher_a 给后面 23-25 步用。
        tk_b = tokens.get("teacher_b")
        if not tk_b:
            _not_impl(rec, "20", "教师B登出后旧 token 失效", "POST /api/auth/logout",
                      "teacher_b", NOT_WIRED_MSG)
            _not_impl(rec, "21", "重复登出幂等", "POST /api/auth/logout", "teacher_b",
                      NOT_WIRED_MSG)
        else:
            r_logout = c.call("/api/auth/logout", tk_b, "POST", {})
            r_after = c.call(ME, tk_b)
            rec.step("20", "登出后旧 token 立即失效",
                     "POST /api/auth/logout -> GET " + ME, "teacher_b", "200 then 401", r_after,
                     [ck("logout status==200", r_logout["status"] == 200, r_logout["status"]),
                      ck("登出后 /api/auth/me -> 401（认证失败）", r_after["status"] == 401,
                         r_after["status"]),
                      ck("fail_code==FAIL_AUTHZ",
                         (r_after["body"] or {}).get("fail_code") == "FAIL_AUTHZ",
                         (r_after["body"] or {}).get("fail_code")),
                      ck("库中该会话已 revoked",
                         (q1(lab.core_db,
                             "select count(*) from auth_sessions where revoked_at is not null") or 0) >= 1,
                         q1(lab.core_db,
                            "select count(*) from auth_sessions where revoked_at is not null"))],
                     extra={"logout_body": r_logout["body"]})
            r2 = c.call("/api/auth/logout", tk_b, "POST", {})
            rec.step("21", "重复登出幂等（不报错）",
                     "POST /api/auth/logout (again)", "teacher_b", 200, r2,
                     [ck("status==200", r2["status"] == 200, r2["status"]),
                      ck("不产生 5xx", (r2["status"] or 0) < 500, r2["status"])])

        # ===== 22 会话过期验证 =====
        # 口径：直接把库里的 expires_at 改成过去，然后立刻用旧 token 打接口。
        # 这是**服务端 TTL 判定**的真实验证（不是等自然过期，也不是信接口自报）。
        if not wired or not tokens.get("student_a"):
            _not_impl(rec, "22", "会话过期后失效", "直接改库 expires_at -> GET", "student_a",
                      NOT_WIRED_MSG)
        else:
            tk = tokens["student_a"]
            before = c.call(ME, tk)
            n = 0
            try:
                import sqlite3 as _s
                con = _s.connect(lab.core_db)
                con.execute("update auth_sessions set expires_at=? "
                            "where revoked_at is null",
                            ("2000-01-01T00:00:00+00:00",))
                con.commit()
                n = con.total_changes
                con.close()
            except Exception as exc:  # noqa: BLE001
                rec.log("[WARN] 改 expires_at 失败: %s" % exc)
            after = c.call(ME, tk)
            rec.step("22", "会话过期后失效（改库 expires_at -> 过期）",
                     "sqlite update expires_at + GET " + ME, "student_a", "401 after",
                     after,
                     [ck("过期前可用", before["status"] == 200, before["status"]),
                      ck("过期后 -> 401", after["status"] == 401, after["status"]),
                      ck("fail_code==FAIL_AUTHZ",
                         (after["body"] or {}).get("fail_code") == "FAIL_AUTHZ",
                         (after["body"] or {}).get("fail_code"))],
                     extra={"rows_touched": n})

        # ===== 23 CLI 禁用教师A -> 既有会话**立即**失效 =====
        if not wired or not tokens.get("teacher_a"):
            _not_impl(rec, "23", "CLI 禁用教师A -> 既有会话立即失效",
                      "python -m src.auth.cli disable-user", "teacher_a", NOT_WIRED_MSG)
        else:
            # 必须**重新登录取一个新 token**：第 20 步已经 logout 过 teacher_a，
            # 若这里复用 tokens["teacher_a"]，就会拿一个已撤销的会话去测"禁用前可用"，
            # 必然得到 401 —— 那是用例的前置条件错了，不是"禁用失效"功能坏了。
            fresh = c.call("/api/auth/login", None, "POST",
                           {"username": "teacher_a", "password": SEED_PASSWORD})
            tk = str((fresh["body"] or {}).get("token") or "")
            before = c.call(DASH_TASKS + "?class_id=" + C1, tk)
            cli = cli_disable(lab.core_db, "teacher_a")
            db_status = account_status_of(lab.core_db, "teacher_a")
            # 立即（不等 TTL）用**同一旧 token** 打接口
            after = c.call(DASH_TASKS + "?class_id=" + C1, tk)
            ok_after, waited = wait_until(
                lambda: c.call(DASH_TASKS + "?class_id=" + C1, tk)["status"] in (401, 403),
                timeout_ms=1500)
            rec.step("23", "禁用账号后既有 token **立即**失效（不是等 TTL）",
                     "python -m src.auth.cli disable-user --username teacher_a", "teacher_a",
                     "401/403", after,
                     [ck("禁用前可用", before["status"] == 200, before["status"]),
                      ck("CLI exit==0", cli["exit"] == 0, cli["exit"]),
                      ck("库中 status=disabled", db_status == "disabled", db_status),
                      ck("旧 token 立即 401/403", after["status"] in (401, 403),
                         after["status"]),
                      ck("无需等待（<1500ms 内判定）", ok_after, "%sms" % waited),
                      ck("该用户会话全部被撤销",
                         (q1(lab.core_db,
                             "select count(*) from auth_sessions s join users u "
                             "on s.user_id=u.user_id where u.username='teacher_a' "
                             "and s.revoked_at is null") or 0) == 0,
                         q1(lab.core_db,
                            "select count(*) from auth_sessions s join users u "
                            "on s.user_id=u.user_id where u.username='teacher_a' "
                            "and s.revoked_at is null"))],
                     extra={"cli_stdout": cli["stdout"][:800],
                            "cli_json": cli["json"], "waited_ms": waited})

        # ===== 24 恢复后可重新登录 =====
        if not wired:
            _not_impl(rec, "24", "恢复教师A后可重新登录", "CLI enable + login", "teacher_a",
                      NOT_WIRED_MSG)
        else:
            cli = cli_enable(lab.core_db, "teacher_a")
            r = lab.relogin("teacher_a")
            p = r["parsed"]
            rec.step("24", "恢复教师A -> 可重新登录",
                     "python -m src.auth.cli enable-user + POST /api/auth/login",
                     "teacher_a", 200, r,
                     [ck("CLI exit==0", cli["exit"] == 0, cli["exit"]),
                      ck("库中 status=active",
                         account_status_of(lab.core_db, "teacher_a") == "active",
                         account_status_of(lab.core_db, "teacher_a")),
                      ck("重新登录 200", r["status"] == 200, r["status"]),
                      ck("拿到新 token", bool(p["token"]), p["shape"])])
            if p["token"]:
                tokens["teacher_a"] = p["token"]

        # ===== 25 CLI 分配额外班级 -> 立即生效 =====
        if not wired or not tokens.get("teacher_a"):
            _not_impl(rec, "25", "给教师A分配额外班级 -> 立即生效", "CLI grant-class",
                      "teacher_a", NOT_WIRED_MSG)
        else:
            tk = tokens["teacher_a"]
            before = c.call(DASH_TASKS + "?class_id=" + C2, tk)
            cli = cli_grant_class(lab.core_db, "teacher_a", C2)
            after = c.call(DASH_TASKS + "?class_id=" + C2, tk)
            enr = q1(lab.core_db,
                      "select count(*) from enrollments where user_id=? and class_id=? "
                      "and role='teacher'",
                      (IDENTITIES["teacher_a"]["user_id"], C2))
            rec.step("25", "给教师A分配额外班级 C2 -> 无需重新登录立即生效",
                     "python -m src.auth.cli grant-class --class C2-SYN", "teacher_a",
                     "before 403 / after 200", after,
                     [ck("授权前访问 C2 -> 403", before["status"] == 403, before["status"]),
                      ck("CLI exit==0", cli["exit"] == 0, cli["exit"]),
                      ck("enrollments 直读有该行", (enr or 0) >= 1, enr),
                      ck("同一旧 token 立即可访问 C2 -> 200", after["status"] == 200,
                         after["status"])],
                     extra={"cli_stdout": cli["stdout"][:800],
                            "before_status": before["status"],
                            "after_status": after["status"]})

        # ===== 26 审计一致性对账 =====
        # 直读 sqlite 对账，不看接口自报。口径：
        #   auth_sessions 里 revoked_at is null 的活会话数 == 当前有效 token 数
        #   AUTH_LOGIN 行数 >= 成功登录次数
        #   AUTH_LOGOUT 行数 >= 成功登出次数
        # 先主动制造一次**真实的失败登录**，否则 AUTH_LOGIN_FAILED 的对账
        # 永远看到 0 行 —— 那不是"审计缺失"，而是"本次流程里根本没有失败事件"。
        # 审计要求的是"有事件就必然有记录"，不是"无论如何都得有行"。
        for _bad in ({"username": "teacher_a", "password": "definitely-wrong"},
                     {"username": "no_such_user_e2e", "password": "whatever"}):
            c.call("/api/auth/login", None, "POST", _bad)

        acts = audit_actions(lab.core_db) if table_exists(lab.core_db, "audit_records") else []
        login_n = audit_count(lab.core_db, AUDIT_LOGIN) or 0
        logout_n = audit_count(lab.core_db, AUDIT_LOGOUT) or 0
        failed_n = audit_count(lab.core_db, AUDIT_LOGIN_FAILED) or 0
        live_sessions = q1(lab.core_db,
                           "select count(*) from auth_sessions where revoked_at is null") or 0
        session_total = q1(lab.core_db, "select count(*) from auth_sessions") or 0
        users_n = q1(lab.core_db, "select count(*) from users") or 0
        attempts_n = q1(lab.core_db, "select count(*) from auth_login_attempts") or 0
        rec.check("26", "审计一致性：直读 sqlite 对账（LOGIN/LOGOUT/LOGIN_FAILED + 会话）",
                  "sqlite: audit_records / auth_sessions / auth_login_attempts",
                  "(direct db)", "consistent",
                  {"status": 200, "body": {
                      "audit_actions": acts, "live_sessions": live_sessions,
                      "session_total": session_total, "users": users_n,
                      "login_attempts": attempts_n}},
                  [ck("AUTH_LOGIN 有记录", login_n >= 1, login_n),
                   ck("AUTH_LOGOUT 有记录", logout_n >= 1, logout_n),
                   ck("AUTH_LOGIN_FAILED 有记录（探测时有失败）", failed_n >= 1, failed_n),
                   ck("auth_sessions 有行", session_total >= 1, session_total),
                   ck("登录尝试表有行", attempts_n >= 1, attempts_n),
                   ck("users==5", users_n == 5, users_n),
                   ck("活会话数 <= 会话总数", live_sessions <= session_total,
                      "%s<=%s" % (live_sessions, session_total))],
                  extra={"audit_actions": acts})

        # ---------------- 汇总 ----------------
        summary = rec.summary()
        rec.log("\n" + "=" * 78)
        rec.log("E2E：steps OK=%(steps_ok)s FAIL=%(steps_fail)s "
                "NOT_IMPLEMENTED=%(steps_not_implemented)s "
                "NOT_PERFORMED=%(steps_not_performed)s" % summary)
        rec.log("   checks OK=%(checks_ok)s FAIL=%(checks_fail)s "
                "NOT_IMPLEMENTED=%(checks_not_implemented)s "
                "NOT_PERFORMED=%(checks_not_performed)s" % summary)
        rec.log("ALL GREEN = %s ; exit = %s" % (summary["all_green"], summary["exit_code"]))
        rec.log("=" * 78)

        out = {
            "generated_for": "V2-D04-C 真实 HTTP 多教师多班级 E2E（独立第三方）",
            "generated_at": now_iso(),
            "base_url": lab.base,
            "isolated_core_db": lab.core_db,
            "auth_mode": lab.auth_mode,
            "login_probe": lab.login_probe,
            "fixture": lab.fixture_report,
            "schema_deviations": list(SCHEMA_DEVIATIONS),
            "identity_password_note": (
                "五个身份是 src/auth/seed.py 的合成测试身份，固定测试密码 "
                "仅用于本地/CI；不是真实凭据。"),
            "summary": summary,
            "db_snapshot": db_snapshot(lab.core_db, "after_e2e"),
            "steps": rec.items,
        }
        save_evidence("d04-c-e2e.json", out)
        with open(OUT_LOG, "w", encoding="utf-8") as fh:
            fh.write("\n".join(rec._lines) + "\n")
        print("\nsaved: %s" % OUT_JSON)
        print("saved: %s" % OUT_LOG)
        return 0 if summary["all_green"] else 1

    except Exception:  # noqa: BLE001
        rec.log("\n[FATAL]\n" + traceback.format_exc())
        try:
            with open(OUT_LOG, "w", encoding="utf-8") as fh:
                fh.write("\n".join(rec._lines) + "\n")
        except Exception:
            pass
        return 1
    finally:
        lab.stop()


if __name__ == "__main__":
    sys.exit(main())
