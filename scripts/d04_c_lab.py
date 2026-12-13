# -*- coding: utf-8 -*-
"""V2-D04-C 隔离夹具：**real 认证模式 + 真实登录** 的多教师/多班级环境。

为什么不能用 D-03 的夹具
-----------------------
D-03 的 scripts/d03_c_lab.py 靠覆盖模块级 DEMO_SESSIONS 字典来"多出"
教师二 —— 那是**测试夹具注入**，不是产品能力。D-04 本轮的产品目标恰好就是
"把假身份源换成真身份源"，所以再用 DEMO token 做验收等于自己骗自己：
测的是上一个轮次的假体。

本模块因此强制：

  1. V2_AUTH_MODE=real（默认值，且**显式**设置，不依赖环境残留）
  2. 独立临时 SQLite 库（tempfile.mkdtemp），绝不碰任何既有库
  3. 用 src/auth/seed.py 的 seed_test_identities() 建立五个**真实账号**
     （admin_a / teacher_a / teacher_b / student_a / student_b）
  4. 每个身份都通过 **真实 HTTP** POST /api/auth/login 拿 token
     （绝不直接调 AuthService 绕过 HTTP 层）
  5. 真实 loopback 服务器（make_server + urllib），绝不直调 dispatch

契约依据：docs/specs/D-04-IDENTITY-CONTRACT.md（Lead 冻结 v1）
  * §3.1 登录成功 200，返回 session.token
  * §3.1 登录失败统一 401 + FAIL_AUTHZ（不是 403）
  * §3.4 会话承载 = X-Session-Token 请求头（Bearer 风格）
  * §4   三张表：users / auth_sessions / auth_login_attempts

接线状态自检
------------
A/B 的代码（src/auth/*）与 Lead 的 app.py 接线是分步落地的。本夹具在启动时
**探测** /api/auth/login 是否已接线：未接线时 tokens 为空，验收脚本把相关步骤
记 NOT_IMPLEMENTED（行为不存在 ≠ 行为错误），绝不伪造绿灯。

输出口径
--------
* 真实 HTTP：make_server + urllib，127.0.0.1 随机端口
* 真实 DB：独立 tempfile 库；对账一律直读 sqlite（不是 ORM 缓存）
* 不伪造：接口没实现就记 NOT_IMPLEMENTED / NOT PERFORMED
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ---------------------------------------------------------------------------
# 认证模式必须在*导入 src.api.app 之前*设定：
# resolve() 会在每个请求里读 config.resolve_auth_mode()，而 demo/production
# 的互斥检查发生在解析期。显式 real + 清掉 V2_ENV，是本夹具的第一条纪律。
# ---------------------------------------------------------------------------
AUTH_MODE = os.environ.get("V2_AUTH_MODE") or "real"
if AUTH_MODE.strip().lower() != "real":
    # 不允许被外部环境的 demo 模式"顺手"带偏，否则整轮验收测的是假身份源。
    AUTH_MODE = "real"
os.environ["V2_AUTH_MODE"] = AUTH_MODE
if str(os.environ.get("V2_ENV") or "").strip().lower() in ("production", "prod"):
    # 生产模式会拒种合成身份；本夹具明确是本地/CI 隔离环境。
    os.environ.pop("V2_ENV", None)

EVID = os.path.join(ROOT, "reports", "phase-05", "d04-c-evidence")

#: 权威身份（来自 src/auth/seed.py 的 SEED_IDENTITIES，此处只作断言镜像）
IDENTITIES = {
    "admin_a":   {"user_id": "U-ADMIN-A", "role": "admin"},
    "teacher_a": {"user_id": "U-TEACH-A", "role": "teacher", "class_id": "C1-SYN"},
    "teacher_b": {"user_id": "U-TEACH-B", "role": "teacher", "class_id": "C2-SYN"},
    "student_a": {"user_id": "U-STUD-A", "role": "student", "class_id": "C1-SYN"},
    "student_b": {"user_id": "U-STUD-B", "role": "student", "class_id": "C2-SYN"},
}

#: **仅测试用**固定密码（与 src/auth/seed.py 同源；报告里必须写明）
SEED_PASSWORD = "Test-Passw0rd!2026"

C1 = "C1-SYN"
C2 = "C2-SYN"

#: 跨班泄漏扫描用的"C2 标记"。教师 A 的任何 GET 响应里都不允许出现这些串。
C2_MARKERS = (
    "C2-SYN",
    "U-STUD-B", "U-TEACH-B",
    "TV-SYN-C2-001", "TV-SYN-OTHER-CLASS",
    "PT-SYN-OTHER", "TR-SYN-B",
)

#: 响应体里绝不允许出现的凭据/哈希片段（S12）。
HASH_MARKERS = ("password_hash", "$argon2id$", "$scrypt$", "$2b$", "$pbkdf2$")

#: 契约 §4 与实测实现的**列名偏差**。
#:
#: 本文件只读、不修 src/，但直读 sqlite 对账必须用**真实列名**，否则查询会
#: 静默返回 None（等于放弃证据）。因此这里显式记录两套名字：
#:   users.account_status   -> 实测 users.status
#:   auth_sessions.revoke_reason -> 实测不存在（有 client_hint）
#:   auth_login_attempts.success/attempted_at/ip_digest
#:                          -> 实测 succeeded/created_at/（无 ip_digest，有 reason/client_hint）
SCHEMA_DEVIATIONS = (
    ("users", "account_status", "status"),
    ("auth_sessions", "revoke_reason", "(absent; has client_hint)"),
    ("auth_login_attempts", "success", "succeeded"),
    ("auth_login_attempts", "attempted_at", "created_at"),
    ("auth_login_attempts", "ip_digest", "(absent; has reason/client_hint)"),
)

#: 审计动作名（契约 §3.2 与 A 的实现）
AUDIT_LOGIN = "AUTH_LOGIN"
AUDIT_LOGOUT = "AUTH_LOGOUT"
AUDIT_LOGIN_FAILED = "AUTH_LOGIN_FAILED"
AUDIT_ADMIN_DISABLE = "AUTH_ADMIN_DISABLE"
AUDIT_ADMIN_ENABLE = "AUTH_ADMIN_ENABLE"
AUDIT_ADMIN_GRANT_CLASS = "AUTH_ADMIN_GRANT_CLASS"

#: 认证三表（契约 §4）
AUTH_TABLES = ("users", "auth_sessions", "auth_login_attempts")

#: 业务表（沿用 D-03 的对账口径）
BIZ_TABLES = (
    "published_tasks", "task_claims", "training_progress_events",
    "training_runs", "audit_records", "enrollments", "difficulty_records",
)


# ------------------------------------------------------------------ HTTP 客户端
class Client:
    """真实 loopback HTTP 客户端（urllib，零第三方依赖）。

    刻意保留 raw 字段：S12/S14 要扫描**原始响应文本**而不是解析后的 dict，
    因为"响应体里有没有回显密码"必须按字节判断。
    """

    def __init__(self, base: str):
        self.base = base

    def call(self, path: str, token: str = "", method: str = "GET", body=None,
             timeout: int = 60):
        data = None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Session-Token"] = token
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = {"_raw": raw[:400]}
                return {"status": resp.status, "body": payload,
                        "ms": round((time.perf_counter() - t0) * 1000, 1),
                        "raw": raw, "headers": dict(resp.headers)}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {"_raw": raw[:400]}
            return {"status": exc.code, "body": payload,
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "raw": raw, "headers": dict(exc.headers or {})}
        except Exception as exc:  # noqa: BLE001
            return {"status": None,
                    "body": {"_error": type(exc).__name__ + ": " + str(exc)},
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "raw": "", "headers": {}}


# ------------------------------------------------------------------ 数据库直读
def db(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def table_exists(path: str, table: str) -> bool:
    con = db(path)
    try:
        row = con.execute(
            "select name from sqlite_master where type='table' and name=?",
            (table,)).fetchone()
        return row is not None
    finally:
        con.close()


def q1(path: str, sql: str, params=()):
    """单值查询；SQL 出错返回 None（调用方必须显式处理 None，不得当成 0）。"""
    con = db(path)
    try:
        row = con.execute(sql, params).fetchone()
        return None if row is None else row[0]
    except sqlite3.Error:
        return None
    finally:
        con.close()


def qall(path: str, sql: str, params=()):
    con = db(path)
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def db_snapshot(path: str, label: str) -> dict:
    """直读真实行数（不是 ORM 缓存）。缺表记 'MISSING'，绝不记 0。"""
    out = {"label": label, "db": os.path.basename(path), "counts": {}}
    con = db(path)
    try:
        for t in AUTH_TABLES + BIZ_TABLES:
            try:
                out["counts"][t] = con.execute(
                    "select count(*) from " + t).fetchone()[0]
            except sqlite3.Error:
                out["counts"][t] = "MISSING"
    finally:
        con.close()
    return out


def audit_count(path: str, action: str):
    return q1(path, "select count(*) from audit_records where action=?",
              (action,))


def audit_actions(path: str):
    return qall(path,
                "select action, count(*) as n from audit_records "
                "group by action order by action")


def table_columns(path: str, table: str):
    """真实列名（PRAGMA table_info）。表不存在 -> []，不抛错。"""
    con = db(path)
    try:
        return [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def pick_col(path: str, table: str, *candidates):
    """在候选列名里取第一个真实存在的；都不存在返回 None（调用方必须处理）。

    为什么需要它：契约 §4 与实现存在列名偏差（见 SCHEMA_DEVIATIONS）。
    直读对账若写死契约名，会得到"查不到"而不是"值不对"，等于没有证据。
    """
    cols = set(table_columns(path, table))
    for c in candidates:
        if c in cols:
            return c
    return None


def status_col(path: str) -> str:
    """账号状态列：契约叫 account_status，实现叫 status。"""
    return pick_col(path, "users", "account_status", "status") or "status"


def user_row(path: str, username: str):
    return qall(path, "select * from users where username=?", (username,))


def account_status_of(path: str, username: str):
    """直读某账号的当前状态；查不到返回 None（≠ 'active'）。"""
    col = status_col(path)
    return q1(path, "select %s from users where username=?" % col, (username,))


def set_account_status_direct(path: str, username: str, status: str) -> int:
    """**直接改库**改账号状态。S20 专用：绕过所有业务层，模拟"库已禁用"。

    这是安全验收的正确做法：不能只验证"重新登录被拒"，必须验证手里已有的
    旧 token 立刻不能再用。直接改库能排除"接口没实现所以没测到"的假绿。
    返回受影响行数（0 表示账号不存在，调用方必须显式处理）。
    """
    col = status_col(path)
    con = sqlite3.connect(path)
    try:
        cur = con.execute("update users set %s=? where username=?" % col,
                          (status, username))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


def set_user_role_direct(path: str, username: str, role: str) -> int:
    """直接改库改全局角色（用于验证"库里的角色变化是否即时生效"）。"""
    con = sqlite3.connect(path)
    try:
        cur = con.execute("update users set role=? where username=?", (role, username))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


def add_enrollment_direct(path: str, user_id: str, class_id: str, role: str,
                          tenant_id: str = "TEN-SYN") -> int:
    """直接写一条 enrollments（第 25 步"分配额外班级"的兜底路径）。"""
    con = sqlite3.connect(path)
    try:
        hit = con.execute(
            "select 1 from enrollments where user_id=? and class_id=?",
            (user_id, class_id)).fetchone()
        if hit:
            con.execute("update enrollments set role=? where user_id=? and class_id=?",
                        (role, user_id, class_id))
            con.commit()
            return 0
        con.execute("insert into enrollments (user_id, class_id, role, tenant_id) "
                    "values (?,?,?,?)", (user_id, class_id, role, tenant_id))
        con.commit()
        return 1
    finally:
        con.close()


def session_rows(path: str, username: str = None):
    if username:
        return qall(path,
                    "select s.* from auth_sessions s join users u "
                    "on s.user_id=u.user_id where u.username=? order by s.id",
                    (username,))
    return qall(path, "select * from auth_sessions order by id")


def login_attempts(path: str, username: str = None):
    """登录尝试行；成功列在契约里叫 success、实测叫 succeeded（自动适配）。"""
    okcol = pick_col(path, "auth_login_attempts", "success", "succeeded") or "succeeded"
    if username:
        return qall(path,
                    "select *, %s as _success from auth_login_attempts "
                    "where username=? order by id" % okcol, (username,))
    return qall(path, "select *, %s as _success from auth_login_attempts "
                      "order by id" % okcol)


# ------------------------------------------------------------------ 结果记录器
def ck(name, ok, detail=""):
    return {"name": name, "pass": bool(ok), "detail": detail}


STATUS_OK = "OK"
STATUS_FAIL = "FAIL"
STATUS_NOT_IMPL = "NOT_IMPLEMENTED"
STATUS_NOT_PERF = "NOT_PERFORMED"


def is_route_missing(result: dict) -> bool:
    """接口是否「根本没接线」：app.dispatch 的兜底 404 会带 'no such route'。"""
    if (result or {}).get("status") != 404:
        return False
    msg = str(((result or {}).get("body") or {}).get("message") or "")
    return "no such route" in msg


class Recorder:
    """结构化结果：每一步保留原始响应体，供证据 json 与报告引用。"""

    def __init__(self):
        self.items = []
        self._lines = []

    def log(self, msg=""):
        try:
            print(msg)
        except UnicodeEncodeError:
            print(str(msg).encode("utf-8", "replace").decode("ascii", "replace"))
        self._lines.append(str(msg))

    def _emit(self, kind, rid, name, entry, identity, expected, result, checks,
              extra=None, status=None):
        checks = checks or []
        ok = all(bool(c.get("pass")) for c in checks) if checks else False
        if status in (STATUS_NOT_IMPL, STATUS_NOT_PERF):
            pass
        elif is_route_missing(result):
            status = STATUS_NOT_IMPL
        else:
            status = STATUS_OK if ok else STATUS_FAIL
        rec = {
            "kind": kind, "id": rid, "name": name, "entry": entry,
            "identity": identity, "expected_status": expected,
            "actual_status": (result or {}).get("status"),
            "latency_ms": (result or {}).get("ms"),
            "status": status, "checks": checks,
            "response": (result or {}).get("body"),
        }
        if extra:
            rec["extra"] = extra
        self.items.append(rec)
        self.log("\n[%s %-4s] %s" % (kind.upper(), rid, name))
        self.log("  entry   : %s" % entry)
        self.log("  identity: %s" % identity)
        self.log("  http    : expected=%s actual=%s (%sms)" % (
            expected, (result or {}).get("status"), (result or {}).get("ms")))
        for c in checks:
            self.log("  check   : [%s] %s -> %s" % (
                "PASS" if c.get("pass") else "FAIL",
                c.get("name"), c.get("detail")))
        if status == STATUS_NOT_IMPL:
            self.log("  >>> 该接口在本轮**尚未接线**（app.dispatch 兜底 404）："
                     "记 NOT IMPLEMENTED，不算通过。")
        return rec

    def step(self, rid, name, entry, identity, expected, result, checks,
             extra=None, status=None):
        return self._emit("step", rid, name, entry, identity, expected, result,
                          checks, extra, status)

    def check(self, rid, name, entry, identity, expected, result, checks,
              extra=None, status=None):
        return self._emit("check", rid, name, entry, identity, expected, result,
                          checks, extra, status)

    def not_performed(self, rid, name, reason, entry="(none)", identity="(none)"):
        rec = {"kind": "check", "id": rid, "name": name, "entry": entry,
               "identity": identity, "expected_status": None,
               "actual_status": None, "latency_ms": None,
               "status": STATUS_NOT_PERF, "checks": [],
               "reason": reason, "response": None}
        self.items.append(rec)
        self.log("\n[CHECK %-4s] %s" % (rid, name))
        self.log("  >>> NOT PERFORMED: %s" % reason)
        return rec

    def summary(self, exit_on_fail=True):
        steps = [i for i in self.items if i["kind"] == "step"]
        checks = [i for i in self.items if i["kind"] == "check"]

        def cnt(rows, st):
            return sum(1 for r in rows if r["status"] == st)

        s = {
            "steps_total": len(steps),
            "steps_ok": cnt(steps, STATUS_OK),
            "steps_fail": cnt(steps, STATUS_FAIL),
            "steps_not_implemented": cnt(steps, STATUS_NOT_IMPL),
            "steps_not_performed": cnt(steps, STATUS_NOT_PERF),
            "checks_total": len(checks),
            "checks_ok": cnt(checks, STATUS_OK),
            "checks_fail": cnt(checks, STATUS_FAIL),
            "checks_not_implemented": cnt(checks, STATUS_NOT_IMPL),
            "checks_not_performed": cnt(checks, STATUS_NOT_PERF),
        }
        s["all_green"] = (s["steps_fail"] == 0 and s["checks_fail"] == 0
                          and s["steps_not_implemented"] == 0
                          and s["checks_not_implemented"] == 0)
        s["exit_code"] = 0 if s["all_green"] else 1
        return s


# ------------------------------------------------------------- 登录与令牌解析
def parse_login(r: dict) -> dict:
    """从真实登录响应里取出 token 与用户视图（契约 §3.1）。

    容错：A 的实现若把 token 放顶层或其他键，这里也认，但会记录实际形状，
    便于在报告里指出「与契约 §3.1 不一致」。
    """
    body = r.get("body") if isinstance(r, dict) else None
    out = {"token": "", "user": {}, "session": {}, "shape": "unknown",
           "status": (r or {}).get("status")}
    if not isinstance(body, dict):
        return out
    sess = body.get("session")
    user = body.get("user")
    if isinstance(sess, dict):
        out["session"] = sess
        tok = sess.get("token")
        if tok:
            out["token"] = str(tok)
            out["shape"] = "session.token"
    if isinstance(user, dict):
        out["user"] = user
    if not out["token"]:
        for k in ("token", "session_token", "access_token", "auth_token"):
            v = body.get(k)
            if v:
                out["token"] = str(v)
                out["shape"] = "top-level." + k
                break
    return out


def api_login(client: Client, username: str, password: str) -> dict:
    """真实 HTTP 登录。返回原始响应 + 解析结果（不抛错，由调用方断言）。"""
    r = client.call("/api/auth/login", "", "POST",
                    {"username": username, "password": password})
    r["parsed"] = parse_login(r)
    return r


def wait_until(pred, timeout_ms=2000, interval_ms=25):
    """轮询直到 pred() 为真或超时；返回 (ok, waited_ms)。

    S20「禁用后**立即**失效」需要一个可度量口径：不等待 TTL，
    但也不能因为一次网络抖动就判失败 —— 给一个很短的上限。
    """
    t0 = time.perf_counter()
    while (time.perf_counter() - t0) * 1000 < timeout_ms:
        try:
            if pred():
                return True, round((time.perf_counter() - t0) * 1000, 1)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval_ms / 1000.0)
    return False, round((time.perf_counter() - t0) * 1000, 1)


def classify_login_probe(probe: dict) -> dict:
    """判断 POST /api/auth/login 到底有没有接线。

    为什么不能只看状态码
    --------------------
    实测（HEAD 3ba7da0 + A/B 部分落地）：
      未接线时，dispatch 第 411 行 `ctx = self.resolve(headers)` 先跑，
      没有 token -> 抛 FAIL_AUTHZ -> **403**，根本走不到 auth_routes。
    所以「非 404」不代表接线成功。必须区分两种 403：

      (a) resolve 拦截：message 含 "X-Session-Token" / "demo session table"
          -> 未接线（登录请求被鉴权闸门挡在门外）
      (b) 真实认证失败：fail_code=FAIL_AUTHZ 且 message 形如
          "invalid username or password"（契约 §3.1）
          -> 已接线（只是探测用了错密码，这本身是正确行为）

    判定顺序：404 no-such-route > 200 有 token > (b) > (a) > 其它一律未接线。
    绝不把"看不出所以然"当成通过。
    """
    st = (probe or {}).get("status")
    body = (probe or {}).get("body") or {}
    msg = str(body.get("message") or "") if isinstance(body, dict) else ""
    fc = str(body.get("fail_code") or "") if isinstance(body, dict) else ""

    if is_route_missing(probe):
        return {"wired": False, "verdict": "NOT_WIRED_404",
                "why": "/api/auth/login 不存在（app.dispatch 兜底 404 no such route）"}
    if st == 200 and parse_login(probe).get("token"):
        return {"wired": True, "verdict": "WIRED_OK",
                "why": "登录成功并返回 token"}
    if "x-session-token" in msg.lower() or "demo session" in msg.lower():
        return {"wired": False, "verdict": "NOT_WIRED_RESOLVE_GATE",
                "why": "登录请求被 dispatch 的 resolve() 鉴权闸门先拦截（app.py 尚未接线 "
                       "dispatch_unauthenticated）：" + (msg[:160] or "(no message)")}
    if fc == "FAIL_AUTHZ" and ("invalid username or password" in msg.lower()):
        return {"wired": True, "verdict": "WIRED_REAL_AUTH",
                "why": "已接线：真实认证路径返回统一 'invalid username or password'"}
    if st == 401 and fc == "FAIL_AUTHZ":
        return {"wired": True, "verdict": "WIRED_401",
                "why": "已接线：401 + FAIL_AUTHZ（契约 §3.1 口径）"}
    return {"wired": False, "verdict": "NOT_WIRED_OTHER",
            "why": "登录探测未得到可判定的响应（status=%r, fail_code=%r, msg=%r）"
                   % (st, fc, msg[:120])}


# --------------------------------------------------------------------- 隔离应用
class Lab:
    """一个实例 = 一个隔离应用 + 一个真实 HTTP 服务器 + 真实登录的五个身份。"""

    def __init__(self, prefix="d04_c_", auth_mode=AUTH_MODE):
        self.tmp = tempfile.mkdtemp(prefix=prefix)
        self.core_db = os.path.join(self.tmp, "biz.db")
        self.ckpt_db = os.path.join(self.tmp, "ckpt.db")
        self.trace = os.path.join(self.tmp, "trace.jsonl")
        self.auth_mode = auth_mode
        self.app = None
        self.server = None
        self.base = ""
        self.tokens = {}
        self.principals = {}
        self.fixture_report = {}
        self.login_probe = {}

    # ------------------------------------------------------------------
    def start(self):
        os.environ["V2_AUTH_MODE"] = self.auth_mode
        try:
            # 关键：先 import A 的模型，让三张表注册进 persistence 的 Base.metadata。
            # V2Application.__init__ 里的 init_db() 会 create_all；
            # 若模型没被 import 过，create_all 看不见它们（表就不存在）。
            import src.auth.models  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            self.fixture_report["auth_models_import_error"] = (
                type(exc).__name__ + ": " + str(exc))

        from src.api.app import V2Application, make_server

        self.app = V2Application(self.core_db, self.ckpt_db, self.trace)

        # 真实身份种子（不是 DEMO token）
        self._seed_identities()

        # 真实 HTTP 服务器（loopback，随机端口）
        self.server = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

        # 真实登录（每个身份都走 POST /api/auth/login）
        self._login_all()
        return self

    def _seed_identities(self):
        rep = {"seed_ok": False, "tables": {}, "seed_stdout": {}}
        try:
            from src.auth.seed import seed_test_identities, describe_seed
            with self.app.Session() as s:
                rep["seed_result"] = seed_test_identities(s)
            rep["seed_ok"] = True
            rep["descriptor"] = describe_seed()
        except Exception as exc:  # noqa: BLE001
            rep["seed_error"] = type(exc).__name__ + ": " + str(exc)
        for t in AUTH_TABLES:
            rep["tables"][t] = table_exists(self.core_db, t)
        # 直读库确认账号真的落盘（不是只看 seed 的返回值）
        rep["users_in_db"] = qall(
            self.core_db, "select username, user_id, role, account_status "
                          "from users order by username") \
            if rep["tables"].get("users") else []
        rep["enrollments_in_db"] = qall(
            self.core_db, "select user_id, class_id, role from enrollments "
                          "order by user_id") \
            if table_exists(self.core_db, "enrollments") else []
        self.fixture_report["identities"] = rep

    def _login_all(self):
        c = Client(self.base)
        probe = c.call("/api/auth/login", "", "POST",
                       {"username": "teacher_a", "password": SEED_PASSWORD})
        verdict = classify_login_probe(probe)
        self.login_probe = {
            "wired": verdict["wired"],
            "verdict": verdict["verdict"],
            "why": verdict["why"],
            "status": probe.get("status"),
            "body": probe.get("body"),
            "auth_mode_env": os.environ.get("V2_AUTH_MODE"),
        }
        if not self.login_probe["wired"]:
            self.fixture_report["login"] = {
                "wired": False,
                "verdict": verdict["verdict"],
                "reason": verdict["why"],
                "probe_status": probe.get("status"),
                "probe_body": probe.get("body"),
            }
            return

        per = {}
        for username in IDENTITIES:
            r = api_login(c, username, SEED_PASSWORD)
            p = r["parsed"]
            per[username] = {
                "status": r["status"],
                "token_present": bool(p["token"]),
                "token_prefix": (p["token"][:6] + "…") if p["token"] else "",
                "shape": p["shape"],
                "user": p["user"],
                "session": {k: v for k, v in (p["session"] or {}).items()
                            if k != "token"},
            }
            if p["token"]:
                self.tokens[username] = p["token"]
                self.principals[username] = p
        self.fixture_report["login"] = {"wired": True, "per_identity": per}
        self.fixture_report["tokens_captured"] = sorted(self.tokens)

    def relogin(self, username, password=SEED_PASSWORD):
        """重新登录（禁用/恢复、登出后再登录等场景用）。"""
        r = api_login(self.client(), username, password)
        p = r["parsed"]
        if p["token"]:
            self.tokens[username] = p["token"]
            self.principals[username] = p
        return r

    def client(self):
        return Client(self.base)

    # ------------------------------------------------------------------
    def stop(self):
        try:
            if self.server is not None:
                self.server.shutdown()
        except Exception:
            pass

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False


def make_lab(prefix="d04_c_", auth_mode=AUTH_MODE):
    """任务书要求的入口：返回 (app, srv, base_url, db_path, tokens_dict)。"""
    lab = Lab(prefix, auth_mode).start()
    return lab.app, lab.server, lab.base, lab.core_db, lab.tokens


# ------------------------------------------------------------- 业务操作捷径
def create_and_publish(client, token, class_id, title, steps, deadline="",
                       course_code="ROB-OFL"):
    """教师创建草稿 + 发布；返回 (task_id, task_version_id, create_resp, pub_resp)。"""
    body = {"class_id": class_id, "course_code": course_code, "title": title,
            "goal": title + "（D-04-C 验收用）",
            "steps": [{"title": s, "detail": s} for s in steps],
            "requirements": "D-04-C 独立验收构造", "deadline": deadline}
    r_create = client.call("/api/teacher/tasks", token, "POST", body)
    task_id = (r_create["body"] or {}).get("task_id") or ""
    r_pub = client.call("/api/teacher/tasks/%s/publish" % task_id, token,
                        "POST", {}) if task_id else {"status": None, "body": {}}
    tv = (r_pub["body"] or {}).get("task_version_id") or ""
    return task_id, tv, r_create, r_pub


def student_flow(client, token, task_version_id, steps_to_do, submit=True):
    """学生真实流程：领取 -> 记录 N 步进度 -> 提交。"""
    out = {}
    out["claim"] = client.call("/api/student/tasks/%s/claim" % task_version_id,
                               token, "POST", {})
    claim_id = (out["claim"]["body"] or {}).get("claim_id") or ""
    out["claim_id"] = claim_id
    out["progress"] = []
    for n in steps_to_do:
        r = client.call("/api/student/tasks/%s/progress" % task_version_id,
                        token, "POST",
                        {"step_no": n, "event": "step_done",
                         "note": "D-04-C 第 %d 步" % n})
        out["progress"].append(r)
    out["submit"] = None
    if submit:
        out["submit"] = client.call(
            "/api/student/tasks/%s/submit" % task_version_id, token, "POST", {})
    return out


# ------------------------------------------------------- 真实 CLI 账号管理（产品能力）
def run_cli(db_path: str, *args, password: str = "", timeout: int = 120) -> dict:
    """真实执行 `python -m src.auth.cli ...`，返回 (exit, stdout, stderr, json)。

    为什么第 23-25 步必须用真 CLI 而不是直连库
    ------------------------------------------
    任务书要求验证「管理员禁用账号 / 分配班级」是**产品能力**。直连 sqlite 只能
    证明"库里改一行会让鉴权失败"，证明不了"产品提供了这条管理链路"。CLI 是本轮
    冻结的管理入口（契约 §6 不开放注册，账号靠 CLI 初始化），所以用它才是真的。
    直连库仅作为 CLI 不可用时的**降级路径**，并在证据里显式标 transport。
    """
    cmd = [sys.executable, "-m", "src.auth.cli", "--db", db_path] + list(args)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("V2_AUTH_MODE", "real")
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=ROOT, input=(password + "\n") if password else "",
                          capture_output=True, text=True, timeout=timeout,
                          env=env, encoding="utf-8", errors="replace")
    out = proc.stdout or ""
    parsed = None
    try:
        parsed = json.loads(out)
    except Exception:
        parsed = None
    return {
        "argv": args, "exit": proc.returncode,
        "stdout": out[:4000], "stderr": (proc.stderr or "")[-2000:],
        "json": parsed, "ms": round((time.perf_counter() - t0) * 1000, 1),
        "transport": "CLI",
    }


def cli_disable(db_path: str, username: str) -> dict:
    """真实 CLI 禁用账号（内部同时 revoke_all_for_user，S20 的关键）。"""
    return run_cli(db_path, "disable-user", "--username", username)


def cli_enable(db_path: str, username: str) -> dict:
    return run_cli(db_path, "enable-user", "--username", username)


def cli_grant_class(db_path: str, username: str, class_id: str) -> dict:
    return run_cli(db_path, "grant-class", "--username", username,
                   "--class", class_id)


def cli_create_user(db_path: str, username: str, role: str, class_id: str = "",
                    password: str = "") -> dict:
    args = ["create-user", "--username", username, "--role", role,
            "--password-stdin"]
    if class_id:
        args += ["--class", class_id]
    return run_cli(db_path, *args, password=password or SEED_PASSWORD)


def cli_list_users(db_path: str) -> dict:
    return run_cli(db_path, "list-users")


def cli_show_user(db_path: str, username: str) -> dict:
    return run_cli(db_path, "show-user", "--username", username)


# ------------------------------------------------------------- 管理员/账号操作
def admin_set_status(client, admin_token, username, status,
                     operation_id=None, db_path=None):
    """管理员启用/禁用账号。

    两条路径，返回值都带 "transport" 字段说明走的是哪条：
      * HTTP：POST/PUT /api/auth/admin/users/{username}/status（产品能力）
      * DIRECT_DB：直接改库（**接口未接线时的降级**，只能证明"库状态影响鉴权"，
        不能证明"管理员能通过产品禁用账号"——报告里必须分开写）
    """
    body = {"status": status,
            "operation_id": operation_id or ("OP-ADMIN-%s-%s" % (username, status))}
    out = []
    for path in ("/api/auth/admin/users/%s/status" % username,
                 "/api/auth/users/%s/status" % username):
        for method in ("POST", "PUT"):
            r = client.call(path, admin_token, method, body)
            out.append({"path": path, "method": method, "status": r["status"],
                        "body": r["body"]})
            if not is_route_missing(r) and r["status"] not in (None, 404):
                r["transport"] = "HTTP"
                return r
    if db_path:
        n = set_account_status_direct(db_path, username, status)
        return {"status": None, "transport": "DIRECT_DB", "rowcount": n,
                "body": {"attempts": out}, "raw": ""}
    return {"status": None, "transport": "UNWIRED", "body": {"attempts": out},
            "raw": ""}


def admin_grant_class(client, admin_token, username, class_id,
                      operation_id=None, db_path=None, user_id=None):
    """管理员给教师追加班级授权。

    与 admin_set_status 同构：优先真实 HTTP，未接线时降级直连库并显式标注
    transport=DIRECT_DB（只证明授权语义，不证明产品有该管理能力）。
    """
    body = {"class_id": class_id,
            "operation_id": operation_id or ("OP-ADMIN-GRANT-%s-%s"
                                             % (username, class_id))}
    out = []
    for path in ("/api/auth/admin/users/%s/classes" % username,
                 "/api/auth/admin/grants"):
        for method in ("POST", "PUT"):
            r = client.call(path, admin_token, method, body)
            out.append({"path": path, "method": method, "status": r["status"],
                        "body": r["body"]})
            if not is_route_missing(r) and r["status"] not in (None, 404):
                r["transport"] = "HTTP"
                return r
    if db_path and user_id:
        n = add_enrollment_direct(db_path, user_id, class_id, "teacher")
        return {"status": None, "transport": "DIRECT_DB", "rowcount": n,
                "body": {"attempts": out}, "raw": ""}
    return {"status": None, "transport": "UNWIRED", "body": {"attempts": out},
            "raw": ""}


# ------------------------------------------------------------------ 证据输出
def save_evidence(name, payload):
    os.makedirs(EVID, exist_ok=True)
    path = os.path.join(EVID, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    return path


def banner(title):
    line = "=" * 78
    print(line)
    print(title)
    print(line)


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


if __name__ == "__main__":
    # 冒烟：起隔离环境、真实登录、打印快照。用于快速确认 A/B 是否已接线。
    banner("D-04-C 隔离夹具冒烟（real 模式 + 真实登录）")
    lab = Lab("d04_c_smoke_").start()
    try:
        print("base_url  :", lab.base)
        print("core db   :", lab.core_db)
        print("auth_mode :", lab.auth_mode)
        print("login wired:", lab.login_probe.get("wired"),
              "verdict:", lab.login_probe.get("verdict"),
              "probe_status:", lab.login_probe.get("status"))
        print("login why  :", lab.login_probe.get("why"))
        print("tokens    :", sorted(lab.tokens))
        print("fixture   :", json.dumps(lab.fixture_report, ensure_ascii=False,
                                        indent=1)[:2000])
        print("db snapshot:", json.dumps(db_snapshot(lab.core_db, "after_start"),
                                         ensure_ascii=False))
        c = lab.client()
        if lab.tokens:
            r = c.call("/api/auth/me", lab.tokens["teacher_a"])
            print("/api/auth/me status:", r["status"])
            print(json.dumps(r["body"], ensure_ascii=False, indent=1)[:800])
    finally:
        lab.stop()
