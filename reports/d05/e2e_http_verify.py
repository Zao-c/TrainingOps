# -*- coding: utf-8 -*-
"""V2-D05 / Agent C：真实 loopback HTTP 独立验收（V2Application + make_server）。

启动一个真实 ThreadingHTTPServer（127.0.0.1:随机端口），用 http.client
发真实 HTTP 请求，保存**原始响应行/头/体**、数据库事务与审计行快照。

覆盖：
  A. R-1 攻击/恢复：单来源暴力猜测受限、合法用户换来源立即恢复；
  B. R-2 浏览器链路：真实登录 -> Set-Cookie(HttpOnly/Secure/SameSite) ->
     Cookie 鉴权 -> CSRF 拒绝/通过 -> Header Token 客户端兼容；
  C. 生产 real 与 demo 隔离（启动闸门）、跨班权限、会话撤销、服务重启数据保持；
  D. 安全响应头（CSP/nosniff/DENY/no-store）在真实 HTTP 上可见。

所有账号为合成账号，口令只在脚本内生成（不硬编码真实凭据）。
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# 真实认证模式；非生产（生产禁 demo 由 config 闸门单独验证）
os.environ["V2_AUTH_MODE"] = "real"
os.environ.pop("V2_ENV", None)
os.environ["V2_ALLOW_TEST_IDENTITY_SEED"] = "1"

from src.api.app import V2Application, make_server
from src.auth import passwords as PW
from src.auth.models import UserRow, AuthSessionRow, AuthLoginAttemptRow
from src.auth.service import iso, AuthService
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import AuditRecordRow

OUT = ROOT / "reports" / "d05"
OUT.mkdir(parents=True, exist_ok=True)
EVIDENCE = OUT / "e2e_http_evidence.jsonl"
LOG = OUT / "e2e_http_run.log"

PASSWORD = "Syn-D05-Http-" + os.urandom(6).hex()  # 合成、每次运行随机
RESULTS = []


def log(msg):
    line = "[%s] %s" % (datetime.now(timezone.utc).isoformat(), msg)
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def record(step, ok, detail, response=None):
    entry = {"step": step, "ok": bool(ok), "detail": detail,
             "ts": datetime.now(timezone.utc).isoformat()}
    if response is not None:
        entry["response"] = response
    RESULTS.append(entry)
    with EVIDENCE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    log("STEP %-38s %s | %s" % (step, "OK" if ok else "FAIL", str(detail)[:160]))
    return ok


def http_request(conn, method, path, body=None, headers=None):
    h = dict(headers or {})
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8") if not isinstance(body, bytes) else body
        h.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=payload, headers=h)
    r = conn.getresponse()
    raw = r.read()
    hdrs = dict(r.getheaders())
    # 原始响应快照（含 Set-Cookie 等）
    snap = {"status": r.status, "reason": r.reason, "headers": hdrs,
            "body": raw.decode("utf-8", "replace")}
    return r.status, hdrs, raw, snap


def make_user(sf, username, user_id, role, class_id, enrollment_role):
    with sf() as s:
        s.add(UserRow(user_id=user_id, username=username,
                      password_hash=PW.hash_password(PASSWORD),
                      role=role, tenant_id="TEN-SYN", status="active",
                      display_name="合成-" + username,
                      created_at=iso(datetime.now(timezone.utc))))
        from src.persistence.models import EnrollmentRow
        s.add(EnrollmentRow(user_id=user_id, class_id=class_id,
                            role=enrollment_role, tenant_id="TEN-SYN"))
        s.commit()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="v2_d05_c_"))
    db = tmp / "core.db"
    ckpt = tmp / "ckpt.db"
    trace = tmp / "trace.jsonl"
    log("TEMP=" + str(tmp))
    log("PASSWORD (synthetic, per-run random) = " + PASSWORD)

    # 1) 先在独立引擎上建表 + 合成账号（下一步用同一 db 路径起真实服务）
    engine = make_engine("sqlite:///" + str(db))
    init_db(engine, seed_synthetic_p01)
    sf = make_session_factory(engine)
    make_user(sf, "teacher_a", "U-D05-TA", "teacher", "C1-SYN", "teacher")
    make_user(sf, "teacher_b", "U-D05-TB", "teacher", "C2-SYN", "teacher")
    make_user(sf, "student_a", "U-D05-SA", "student", "C1-SYN", "student")
    make_user(sf, "victim", "U-D05-VICTIM", "teacher", "C1-SYN", "teacher")

    # 2) 真实 loopback HTTP 服务
    app = V2Application(str(db), str(ckpt), str(trace))
    server = make_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    log("SERVER listening 127.0.0.1:%d auth_mode=%s" % (port, app.auth_mode))
    time.sleep(0.2)

    def conn():
        return http.client.HTTPConnection("127.0.0.1", port, timeout=30)

    try:
        # ---------- A. R-1：单来源攻击 vs 合法用户恢复 ----------
        # 注意：真实 HTTP 下来源来自 make_server 注入的 X-V2-Peer（127.0.0.1）。
        # 所有 loopback 请求属于同一来源桶，因此这里用「同一来源打满 -> 锁定」
        # 验证暴力猜测受限；用「另一来源」需要直接调用 service 注入 client_hint
        # （见同源进程内验证段 A2），因为单机 loopback 无法伪造第二物理 IP。
        c = conn()
        st, h, raw, snap = http_request(c, "GET", "/api/health")
        record("A0_health_real_mode", st == 200 and json.loads(raw)["auth"]["mode"] == "real",
               "health auth.mode=real", snap)

        for i in range(5):
            st, h, raw, snap = http_request(c, "POST", "/api/auth/login",
                                            {"username": "victim", "password": "wrong-%d" % i})
        # 第 6 次用正确密码：应被拒（同来源锁定）
        st, h, raw, snap = http_request(c, "POST", "/api/auth/login",
                                        {"username": "victim", "password": PASSWORD})
        record("A1_single_source_attack_rate_limited",
               st == 401 and json.loads(raw)["message"] == "invalid username or password",
               "6th correct-password attempt blocked with uniform 401", snap)

        # A2：进程内直接验证「合法用户换来源立即恢复」（真实 service 调用，
        # client_hint 模拟不同来源；这与 HTTP 服务共用同一个 db 文件、同一套代码）
        svc = AuthService(sf, ttl_seconds=3600, max_failed_attempts=5,
                          lock_window_seconds=300,
                          global_failed_threshold=20, global_cooldown_seconds=60)
        ok = svc.login("victim", PASSWORD, client_hint="198.51.100.42")
        record("A2_legit_user_recovers_other_source", ok.ok is True,
               "legit user logs in from a different source without waiting 300s")

        # ---------- B. R-2：真实浏览器 Cookie / CSRF 链路 ----------
        c2 = conn()
        st, h, raw, snap = http_request(c2, "POST", "/api/auth/login",
                                        {"username": "teacher_a", "password": PASSWORD})
        set_cookies = [v for k, v in h.items() if k.lower() == "set-cookie"]
        # http.client 的 getheaders 会把多个 Set-Cookie 合并/分列，需从 snap 原始取
        # 重新发一次拿原始多值
        c2b = conn()
        c2b.request("POST", "/api/auth/login",
                    body=json.dumps({"username": "teacher_a", "password": PASSWORD}).encode(),
                    headers={"Content-Type": "application/json"})
        r2 = c2b.getresponse()
        raw2 = r2.read()
        all_cookies = [v for k, v in r2.getheaders() if k.lower() == "set-cookie"]
        snap2 = {"status": r2.status, "headers": dict(r2.getheaders()),
                 "set_cookie_list": all_cookies, "body": raw2.decode("utf-8", "replace")}
        token = json.loads(raw2)["token"]
        sess_cookie = [x for x in all_cookies if x.startswith("v2_session=")][0]
        csrf_cookie = [x for x in all_cookies if x.startswith("v2_csrf=")][0]
        csrf_val = csrf_cookie.split("=", 1)[1].split(";", 1)[0]
        record("B1_login_sets_httponly_secure_cookies",
               "HttpOnly" in sess_cookie and "Secure" in sess_cookie
               and "SameSite=Strict" in sess_cookie and "HttpOnly" not in csrf_cookie,
               "session=HttpOnly/Secure/SameSite=Strict; csrf=readable by JS", snap2)

        cookie_hdr = sess_cookie.split(";", 1)[0] + "; " + csrf_cookie.split(";", 1)[0]
        # B2：浏览器 POST 缺 CSRF -> 403
        st, h, raw, snap = http_request(c2, "POST", "/api/agent/turn",
                                        {"mode": "start", "thread_id": "TH-D05", "message": "hi"},
                                        {"Cookie": cookie_hdr})
        record("B2_browser_post_without_csrf_denied", st == 403,
               "cookie-authenticated POST without CSRF -> 403", snap)
        # B3：带 Cookie + 合法 X-Session-Token 仍不能绕过 CSRF
        st, h, raw, snap = http_request(c2, "POST", "/api/agent/turn",
                                        {"mode": "start", "thread_id": "TH-D05", "message": "hi"},
                                        {"Cookie": cookie_hdr, "X-Session-Token": token})
        record("B3_header_cannot_bypass_csrf", st == 403,
               "cookie path ignores header token; CSRF still required", snap)
        # B4：正确 CSRF -> 通过（不再是 403）
        st, h, raw, snap = http_request(c2, "POST", "/api/agent/turn",
                                        {"mode": "start", "thread_id": "TH-D05", "message": "hi"},
                                        {"Cookie": cookie_hdr, "X-CSRF-Token": csrf_val})
        record("B4_browser_post_with_csrf_passes", st != 403,
               "cookie-authenticated POST with valid CSRF -> not 403 (status=%d)" % st, snap)
        # B5：GET 不要求 CSRF
        st, h, raw, snap = http_request(c2, "GET", "/api/auth/me", headers={"Cookie": cookie_hdr})
        record("B5_browser_get_no_csrf_needed", st == 200,
               "safe method GET works with cookie only", snap)
        # B6：Header Token 客户端（CLI/自动化）不需要 CSRF
        st, h, raw, snap = http_request(c2, "GET", "/api/auth/me",
                                        headers={"X-Session-Token": token})
        record("B6_header_token_client_compatible", st == 200,
               "X-Session-Token client needs no CSRF", snap)
        # B7：安全响应头在真实 HTTP 上可见
        st, h, raw, snap = http_request(c2, "GET", "/api/health")
        need = ("Content-Security-Policy", "X-Content-Type-Options",
                "X-Frame-Options", "Referrer-Policy", "Cache-Control")
        record("B7_security_headers_on_wire", all(k in h for k in need),
               "CSP+nosniff+DENY+no-store present in real HTTP", snap)
        # B8：HTML 内联 script 带 nonce
        st, h, raw, snap = http_request(c2, "GET", "/")
        record("B8_html_csp_nonce_on_wire", b"<script nonce=" in raw and b"<script>" not in raw,
               "inline scripts carry per-response CSP nonce", snap)

        # ---------- C. 跨班权限 / 会话撤销 / 重启保持 ----------
        # 教师 A(C1) 用 Header token 查看 C2 困难 -> 403（跨班隔离）
        st, h, raw, snap = http_request(c2, "GET",
                                        "/api/teacher/difficulties?class_id=C2-SYN",
                                        headers={"X-Session-Token": token})
        record("C1_cross_class_isolation", st == 403,
               "teacher A(C1) reading C2 -> 403 (not 404/empty)", snap)
        # 会话撤销：logout 后 token 失效
        st, h, raw, snap = http_request(c2, "POST", "/api/auth/logout", b"{}",
                                        {"X-Session-Token": token})
        st2, h2, raw2b, snap2b = http_request(c2, "GET", "/api/auth/me",
                                              headers={"X-Session-Token": token})
        record("C2_session_revoked_after_logout", st2 == 401,
               "logout revokes session; subsequent /me -> 401", snap2b)
        # 账号禁用 -> 会话立即失效（直接改库 + revoke_all + validate）
        with sf() as s:
            u = s.query(UserRow).filter(UserRow.username == "victim").one()
            u.status = "disabled"
            s.commit()
        svc.revoke_all_for_user("U-D05-VICTIM", reason="admin_disable")
        record("C3_disabled_account_sessions_dead",
               svc.validate(ok.token) is None,
               "disabled user's previously valid token no longer validates")
        # 服务重启数据保持：关掉 server，用同一 db 再起一个 V2Application
        server.shutdown()
        server.server_close()
        th.join(timeout=5)
        app2 = V2Application(str(db), str(ckpt), str(trace))
        srv2 = make_server(app2, host="127.0.0.1", port=0)
        p2 = srv2.server_address[1]
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        t2.start()
        time.sleep(0.2)
        c3 = http.client.HTTPConnection("127.0.0.1", p2, timeout=30)
        st, h, raw, snap = http_request(c3, "POST", "/api/auth/login",
                                        {"username": "student_a", "password": PASSWORD})
        record("C4_restart_data_persists", st == 200,
               "fresh V2Application on same db: synthetic account still logs in", snap)
        srv2.shutdown(); srv2.server_close(); t2.join(timeout=5)

        # ---------- D. real/demo 隔离（启动闸门） ----------
        from src.auth import config as CFG
        from src.auth.config import AuthConfigError
        try:
            CFG.resolve_auth_mode({"V2_AUTH_MODE": "demo", "V2_ENV": "production"})
            gate = False
        except AuthConfigError:
            gate = True
        record("D1_production_demo_startup_refused", gate,
               "V2_ENV=production + V2_AUTH_MODE=demo -> AuthConfigError (fail fast)")
        record("D2_default_mode_is_real", CFG.resolve_auth_mode({}) == "real",
               "no env -> real (default deny)")

        # 审计行快照（数据库事务证据）
        with sf() as s:
            attempts = s.query(AuthLoginAttemptRow).count()
            sessions = s.query(AuthSessionRow).count()
            audits = s.query(AuditRecordRow).count()
            failed_audits = s.query(AuditRecordRow).filter(
                AuditRecordRow.action == "AUTH_LOGIN_FAILED").count()
        record("E1_audit_rows_present",
               attempts >= 6 and sessions >= 2 and audits >= 1 and failed_audits >= 6,
               "attempts=%d sessions=%d audits=%d failed_audits=%d" %
               (attempts, sessions, audits, failed_audits))

    except Exception:
        log("EXCEPTION\n" + traceback.format_exc())
        record("Z_EXCEPTION", False, traceback.format_exc()[-800:])
        try:
            server.shutdown(); server.server_close()
        except Exception:
            pass
    finally:
        # 汇总
        passed = sum(1 for r in RESULTS if r["ok"])
        failed = [r["step"] for r in RESULTS if not r["ok"]]
        summary = {"total": len(RESULTS), "passed": passed,
                   "failed": len(failed), "failed_steps": failed,
                   "temp_dir": str(tmp), "ts": datetime.now(timezone.utc).isoformat()}
        with (OUT / "e2e_http_summary.json").open("w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        log("SUMMARY " + json.dumps(summary, ensure_ascii=False))
        # 清理临时库（保留证据文件）
        shutil.rmtree(tmp, ignore_errors=True)
        return 0 if not failed else 1


if __name__ == "__main__":
    rc = main()
    print("EXIT=%d" % rc)
    sys.exit(rc)
