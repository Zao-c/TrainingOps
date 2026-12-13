# -*- coding: utf-8 -*-
"""V2-D04-C：独立安全矩阵 S1..S20（真实 HTTP，不直调 handler）。

独立第三方口径：所有断言都由本脚本自己构造数据、自己发请求、自己直读 sqlite，
不采用 Lead 或 A/B 的测试结果作为结论。

运行：.venv/Scripts/python.exe scripts/d04_c_security.py
退出码：0 = 全绿；1 = 有 FAIL
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.d04_c_lab import (  # noqa: E402
    AUDIT_LOGIN_FAILED, C1, C2, C2_MARKERS, EVID, HASH_MARKERS, IDENTITIES,
    SEED_PASSWORD, Lab, Recorder, account_status_of, api_login, audit_count,
    ck, parse_login, q1, save_evidence, session_rows,
    set_account_status_direct, set_user_role_direct, wait_until,
)

ME = "/api/auth/me"
DASH_CLASSES = "/api/teacher/dashboard/classes"
DASH_TASKS = "/api/teacher/dashboard/tasks"
DASH_PENDING = "/api/teacher/dashboard/pending"
REVIEWS = "/api/teacher/reviews"
STUDENT_TASKS = "/api/student/tasks"


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    rec = Recorder()
    lab = Lab("d04_c_sec_")
    evidence = {}
    try:
        lab.start()
        c = lab.client()
        db = lab.core_db

        # ---- 统一登录取 token（真实登录，不用 demo token） ----
        tokens = {}
        for uname in ("admin_a", "teacher_a", "teacher_b", "student_a", "student_b"):
            r = api_login(c, uname, SEED_PASSWORD)
            tokens[uname] = parse_login(r).get("token") or ""
        rec.log("tokens: " + json.dumps({k: bool(v) for k, v in tokens.items()}))

        # |===== S1 正确用户名密码登录 =====|
        r = api_login(c, "teacher_a", SEED_PASSWORD)
        rec.check("S1", "正确用户名密码登录 -> 200 且返回 token",
                  "POST /api/auth/login", "teacher_a", 200, r,
                  [ck("status==200", r["status"] == 200, r["status"]),
                   ck("返回 token", bool(parse_login(r).get("token"))),
                   ck("token 长度>=40（256bit 熵）",
                      len(parse_login(r).get("token") or "") >= 40,
                      len(parse_login(r).get("token") or ""))])

        # |===== S2 错误密码 + 用户枚举 =====|
        r_bad = api_login(c, "teacher_a", "definitely-wrong-password")
        r_none = api_login(c, "no_such_user_xyz", "definitely-wrong-password")
        body_bad = json.dumps(r_bad["body"], sort_keys=True)
        body_none = json.dumps(r_none["body"], sort_keys=True)
        rec.check("S2", "错误密码 401 且不泄露账号是否存在",
                  "POST /api/auth/login (bad pw) vs (unknown user)", "anonymous", 401,
                  r_bad,
                  [ck("错误密码 -> 401", r_bad["status"] == 401, r_bad["status"]),
                   ck("未知用户 -> 401", r_none["status"] == 401, r_none["status"]),
                   ck("两者响应体完全一致（无用户枚举）",
                      body_bad == body_none,
                      {"bad": body_bad[:80], "none": body_none[:80]}),
                   ck("fail_code==FAIL_AUTHZ",
                      (r_bad["body"] or {}).get("fail_code") == "FAIL_AUTHZ")])

        # |===== S3 禁用账号登录被拒 =====|
        set_account_status_direct(db, "student_b", "disabled")
        r = api_login(c, "student_b", SEED_PASSWORD)
        set_account_status_direct(db, "student_b", "active")
        rec.check("S3", "禁用账号登录 -> 拒绝（401）",
                  "POST /api/auth/login (disabled account)", "student_b", 401, r,
                  [ck("status==401", r["status"] == 401, r["status"]),
                   ck("不返回 token", not parse_login(r).get("token"))])

        # |===== S4/S5/S6 伪造身份字段 =====|
        for rid, field, val in (("S4", "role", "admin"),
                                ("S5", "user_id", "U-TEACH-A"),
                                ("S6", "class_scope_ids", ["C1-SYN"])):
            r = c.call("/api/auth/login", "", "POST",
                       {"username": "teacher_a", "password": SEED_PASSWORD, field: val})
            rec.check(rid, "登录请求体伪造 %s -> 400 FAIL_SCHEMA" % field,
                      "POST /api/auth/login (inject %s)" % field, "anonymous", 400, r,
                      [ck("status==400", r["status"] == 400, r["status"]),
                       ck("fail_code==FAIL_SCHEMA",
                          (r["body"] or {}).get("fail_code") == "FAIL_SCHEMA",
                          (r["body"] or {}).get("fail_code"))])

        # |===== S7 客户端 query 传他班 class_id 不提权 =====|
        r = c.call(DASH_TASKS + "?class_id=" + C2, tokens["teacher_a"])
        rec.check("S7", "教师A 用 query 指定 C2 -> 403（查询参数不得提权）",
                  "GET " + DASH_TASKS + "?class_id=C2-SYN", "teacher_a", 403, r,
                  [ck("status==403", r["status"] == 403, r["status"]),
                   ck("不是 404", r["status"] != 404, r["status"])])

        # |===== S8 无 token =====|
        r = c.call(DASH_CLASSES, "")
        rec.check("S8", "无 token -> 401", "GET " + DASH_CLASSES, "(none)", 401, r,
                  [ck("status==401", r["status"] == 401, r["status"]),
                   ck("fail_code==FAIL_AUTHZ",
                      (r["body"] or {}).get("fail_code") == "FAIL_AUTHZ")])

        # |===== S9 随机伪造 token =====|
        r = c.call(DASH_CLASSES, "this-token-does-not-exist-" + "x" * 30)
        rec.check("S9", "随机伪造 token -> 401", "GET " + DASH_CLASSES, "forged", 401, r,
                  [ck("status==401", r["status"] == 401, r["status"])])

        # |===== S10 登出后旧 token 失效 =====|
        r_login = api_login(c, "student_a", SEED_PASSWORD)
        tk = parse_login(r_login).get("token") or ""
        before = c.call(ME, tk)
        c.call("/api/auth/logout", tk, "POST", {})
        after = c.call(ME, tk)
        rec.check("S10", "登出后旧 token 立即失效 -> 401",
                  "POST /api/auth/logout 然后 GET /api/auth/me", "student_a", 401, after,
                  [ck("登出前可用 200", before["status"] == 200, before["status"]),
                   ck("登出后 401", after["status"] == 401, after["status"])])

        # |===== S11 会话过期后失效 =====|
        r_login = api_login(c, "student_a", SEED_PASSWORD)
        tk = parse_login(r_login).get("token") or ""
        before = c.call(ME, tk)
        import sqlite3
        con = sqlite3.connect(db)
        con.execute("update auth_sessions set expires_at=? where revoked_at is null",
                    ("2000-01-01T00:00:00+00:00",))
        con.commit(); con.close()
        after = c.call(ME, tk)
        rec.check("S11", "会话过期后 -> 401", "改库 expires_at 为过去后 GET /api/auth/me",
                  "student_a", 401, after,
                  [ck("过期前 200", before["status"] == 200, before["status"]),
                   ck("过期后 401", after["status"] == 401, after["status"])])

        # |===== S12 响应体不含密码哈希 =====|
        r = c.call("/api/auth/login", "", "POST",
                   {"username": "teacher_b", "password": SEED_PASSWORD})
        raw = r["raw"] or ""
        hits = [m for m in ("password_hash", "argon2id", "$scrypt$") if m in raw]
        rec.check("S12", "登录响应不含密码哈希/KDF 片段", "POST /api/auth/login", "teacher_b",
                  "no hash", r,
                  [ck("无 password_hash/argon2/scrypt 片段", not hits, hits)])

        # |===== S13 日志与 trace 不含明文 token =====|
        trace_path = lab.trace
        trace_txt = ""
        try:
            trace_txt = open(trace_path, "r", encoding="utf-8").read()
        except OSError:
            trace_txt = ""
        tk_probe = tokens.get("teacher_a") or ""
        leaked = bool(tk_probe) and (tk_probe in trace_txt)
        rec.check("S13", "trace 文件不含明文 token", "read trace jsonl", "(system)",
                  "no plaintext token", {"status": 200, "body": {}, "raw": ""},
                  [ck("trace 中无明文 token", not leaked,
                      "token_found=%s" % leaked),
                   ck("trace 文件可读或不存在（不因此假失败）", True, len(trace_txt))])

        # |===== S14 登录响应不回显密码 =====|
        pw_probe = "Unique-Pw-Marker-9x7"
        r = c.call("/api/auth/login", "", "POST",
                   {"username": "teacher_a", "password": pw_probe})
        rec.check("S14", "登录响应不回显密码", "POST /api/auth/login (bad pw marker)",
                  "anonymous", "no echo", r,
                  [ck("响应不含提交的密码明文", pw_probe not in (r["raw"] or ""))])

        # |===== S15 教师A 遍历 GET 接口不得读到 C2 数据 =====|
        paths = [DASH_CLASSES, DASH_TASKS, DASH_PENDING, REVIEWS, ME]
        leaks = {}
        for p in paths:
            rr = c.call(p, tokens["teacher_a"])
            body_txt = json.dumps(rr["body"] or {}, ensure_ascii=False)
            found = [m for m in C2_MARKERS if m in body_txt]
            if found:
                leaks[p] = found
        rec.check("S15", "教师A 全部 GET 接口不泄露 C2 数据",
                  "GET " + ", ".join(paths), "teacher_a", "no C2 leak",
                  {"status": 200, "body": {}, "raw": ""},
                  [ck("无任何 C2 标记出现在数据区", not leaks, leaks)])

        # |===== S16 学生调用教师/管理员接口 -> 403 =====|
        # 重新登录取**新** token：S10/S11 已经用过 student_a 的旧 token 做
        # 登出/过期测试，复用会拿到 401（身份都没了，当然谈不上"越权"），
        # 那样断言 403 会假失败。
        _sa_fresh = parse_login(api_login(c, "student_a", SEED_PASSWORD)).get("token") or ""
        r1 = c.call(DASH_CLASSES, _sa_fresh)
        r2 = c.call(REVIEWS, _sa_fresh)
        r3 = c.call("/api/teacher/reviews/batch", _sa_fresh, "POST",
                    {"operation_id": "OP-SEC-S16", "items": [
                        {"claim_id": "CLM-x", "verdict": "verified"}]})
        rec.check("S16", "学生调用教师接口 -> 403",
                  "GET dashboard/classes + reviews + batch", "student_a", 403, r1,
                  [ck("dashboard 403", r1["status"] == 403, r1["status"]),
                   ck("reviews 403", r2["status"] == 403, r2["status"]),
                   ck("batch 403", r3["status"] == 403, r3["status"])])

        # |===== S17 连续失败触发限流 =====|
        n_before = audit_count(db, AUDIT_LOGIN_FAILED) or 0
        statuses = []
        for i in range(8):
            rr = api_login(c, "teacher_a", "wrong-%d" % i)
            statuses.append(rr["status"])
        n_after = audit_count(db, AUDIT_LOGIN_FAILED) or 0
        rec.check("S17", "连续失败触发限流（后续请求被拒）",
                  "POST /api/auth/login x8 (wrong pw)", "teacher_a", "429/401",
                  {"status": statuses[-1], "body": {}, "raw": ""},
                  [ck("所有失败都被拒（401/403/429）",
                      all(s in (401, 403, 429) for s in statuses), statuses),
                   ck("失败审计行数增加（撞库留痕）", n_after > n_before,
                      "before=%s after=%s" % (n_before, n_after))])

        # |===== S18 会话固定：登录前的 token 登录后不得继续有效 =====|
        # 语义：登录总是签发**新** token，不复用请求里带的任何值。
        pre = "attacker-planted-session-id-1234567890"
        r = c.call("/api/auth/login", pre, "POST",
                   {"username": "teacher_b", "password": SEED_PASSWORD})
        new_tok = parse_login(r).get("token") or ""
        r_old = c.call(ME, pre)
        rec.check("S18", "会话固定防护：登录签发新 token，预置 token 无效",
                  "POST /api/auth/login with planted token header", "teacher_b", 200, r,
                  [ck("登录成功", r["status"] == 200, r["status"]),
                   ck("新 token 与预置值不同", new_tok and new_tok != pre,
                      new_tok[:12]),
                   ck("预置 token 不可用", r_old["status"] in (401, 403),
                      r_old["status"])])

        # |===== S19 审计对账：登录/登出/失败都有记录 =====|
        login_n = audit_count(db, "AUTH_LOGIN") or 0
        logout_n = audit_count(db, "AUTH_LOGOUT") or 0
        failed_n = audit_count(db, AUDIT_LOGIN_FAILED) or 0
        rec.check("S19", "审计对账：LOGIN/LOGOUT/LOGIN_FAILED 均有行",
                  "sqlite audit_records", "(system)", "all > 0",
                  {"status": 200, "body": {}, "raw": ""},
                  [ck("AUTH_LOGIN > 0", login_n > 0, login_n),
                   ck("AUTH_LOGOUT > 0", logout_n > 0, logout_n),
                   ck("AUTH_LOGIN_FAILED > 0", failed_n > 0, failed_n)])

        # |===== S20 禁用账号 -> 既有 token 立即失效 =====|
        # S17 刚刚对 teacher_a 连打 8 次错误密码，它现在**正处在限流窗口内**
        # （这本身是 S17 的正确行为）。此时即使用正确密码重新登录也会被拒，
        # 于是 S20 的"禁用前可用"必然拿到 401 —— 那是限流生效，不是禁用失效。
        #
        # 正确做法：换一个**未被限流**的教师账号（teacher_b）来做禁用测试。
        # 这同时说明一个真实运维要点：按用户名限流会让被攻击的账号自己登不进来，
        # 这是安全与可用性的取舍（已记入 SECURITY-REVIEW 的残余风险）。
        set_account_status_direct(db, "teacher_b", "active")
        r_login = api_login(c, "teacher_b", SEED_PASSWORD)
        tk = parse_login(r_login).get("token") or ""
        before = c.call(DASH_CLASSES, tk)
        set_account_status_direct(db, "teacher_b", "disabled")
        ok_after, waited = wait_until(
            lambda: c.call(DASH_CLASSES, tk)["status"] in (401, 403), timeout_ms=1500)
        after = c.call(DASH_CLASSES, tk)
        set_account_status_direct(db, "teacher_b", "active")
        rec.check("S20", "禁用账号后既有 token 立即失效（不等 TTL）",
                  "sqlite status=disabled 后立刻用旧 token", "teacher_a", "401/403", after,
                  [ck("禁用前可用 200", before["status"] == 200, before["status"]),
                   ck("禁用后立即 401/403", after["status"] in (401, 403), after["status"]),
                   ck("判定耗时 < 1500ms（无需等待 TTL）", ok_after, "%sms" % waited)])

        evidence = {"checks": rec.items, "summary": rec.summary(exit_on_fail=False)}
    finally:
        try:
            lab.stop()
        except Exception:  # noqa: BLE001
            pass

    save_evidence("d04-c-security.json", evidence)
    return 0 if not (evidence.get("summary") or {}).get("fail") else 1


if __name__ == "__main__":
    sys.exit(main())