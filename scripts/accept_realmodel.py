# -*- coding: utf-8 -*-
"""TRAININGOPS-REALMODEL：阶段 1 真实模型收口（A 方案）的独立验收脚本。

这个脚本只做一件事：**用统一启动入口（scripts/run_demo.py）拉起真实 HTTP 服务**，
然后像真实前端那样走完产品主线，用**实际读回**判断通过与否。

为什么必须走 HTTP 而不是进程内调用 dispatch：
  产品主线是「浏览器 -> HTTP -> 应用」。进程内调用能绕过认证、路由和序列化，
  它证明的是「函数能跑」，不是「产品能跑」。

为什么用 SQL 计数而不是响应里的自报字段：
  响应里的 status / record_id 是**服务端拼出来的视图**，它可能为空、可能滞后。
  唯一可信的是「库里到底多了几行」。所以每一步都直接读 SQLite：
    提案前 (0,0) -> 提案后仍是 (0,0) -> 确认后变成 (1,1)，
  再用 HTTP 读回的 record_id 与 SQL 里的行做**交叉比对**，两边必须一致。

退出码（验收门槛，可被 CI/Codex 直接使用）：
    0  全部断言通过
    1  有断言失败（失败摘要已先落盘）
    2  参数/凭据/输出目录问题（未写任何业务库）
    3  服务未能启动

用法：
    python scripts/accept_realmodel.py --credential-file <凭据文件> [--out <新目录>]

安全：
  - 凭据只在子进程环境里用，**本脚本从不打印密钥**；证据里只出现 sha256 前 8 位。
  - 输出目录必须**全新**：已存在且非空一律拒绝，绝不覆盖别人的证据。
"""
import argparse
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STUDENT = "demo-student-a"
TEACHER = "demo-teacher-1"

#: 本机代理会污染 httpx/urllib 的解析（no_proxy 里的 [::1] 会变成 port=':1]'）。
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
              "ALL_PROXY", "all_proxy", "NODE_USE_ENV_PROXY")

#: PostgreSQL 目标。验收必须是**隔离的 SQLite**，不能悄悄连到某个真库上写数据。
PG_VARS = ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN")


# ----------------------------------------------------------------------
# 断言收集：退出码只由这里决定
# ----------------------------------------------------------------------
class Checks:
    """一条断言一行；失败项在结尾统一打印并决定退出码。

    为什么不用 assert：assert 在 -O 下会被剥掉，而且第一条失败就中断，
    看不到「还有哪些也没过」。验收报告需要一次看全。
    """

    def __init__(self):
        self.items = []

    def add(self, name, ok, detail=""):
        self.items.append({"name": name, "ok": bool(ok),
                           "detail": str(detail)[:400]})
        return bool(ok)

    def failed(self):
        return [c for c in self.items if not c["ok"]]

    def summary(self):
        return {"total": len(self.items),
                "passed": sum(1 for c in self.items if c["ok"]),
                "failed": len(self.failed())}


def free_port() -> int:
    """拿一个空闲端口，避免和本机其它演示进程撞车。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def http(method, url, token=None, body=None, timeout=60):
    """最小 stdlib HTTP 客户端，返回 (status, json_or_text)。"""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("X-Session-Token", token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = e.code
    except Exception as exc:  # noqa: BLE001 - 如实记录，不伪装成功
        return -1, {"transport_error": type(exc).__name__}
    try:
        return code, json.loads(raw)
    except ValueError:
        return code, {"raw": raw[:400]}


def isolated_env(extra=None):
    """子进程环境：清代理 + **清 PostgreSQL 目标**。

    不清 PG 目标，run_demo.py 会按 V2_PG_* 去连真库；那等于把验收写进别人的
    业务库。验收只允许落在本脚本自己新建的 SQLite 上。
    """
    env = dict(os.environ)
    for k in PROXY_VARS:
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    for k in PG_VARS:
        env.pop(k, None)
    env["V2_AUTH_MODE"] = "demo"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def isolate_pg_in_process():
    """父进程里也要隔离：协调层复测是**进程内**跑的，会直接读 os.environ。

    返回被清掉的变量名，写进证据（证明这次没有连真库）。
    """
    removed = []
    for k in PG_VARS:
        if k in os.environ:
            removed.append(k)
            del os.environ[k]
    return removed


def wait_ready(base, proc, seconds=90):
    """等 /api/health 真的能应答；进程提前死掉就直接失败。"""
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, "server exited early rc=%s" % proc.returncode
        try:
            code, obj = http("GET", base + "/api/health", timeout=5)
            if code == 200:
                return True, obj
            last = "health status %s" % code
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__
        time.sleep(0.5)
    return False, "timeout waiting for health: %s" % last


def route_meta(obj):
    """只保留可公开的 route_meta 字段；密钥/原始报文一律不落证据。"""
    m = (obj or {}).get("route_meta") or {}
    keys = ("router_kind", "http_status", "model_id", "latency_ms",
            "degraded", "reason", "finish_reason", "key_fingerprint")
    out = {k: m.get(k) for k in keys if k in m}
    return out


def start_server(cred, out_dir, model, tag):
    """用统一启动入口拉起服务（产品主线入口，不是测试夹具）。"""
    port = free_port()
    base = "http://127.0.0.1:%d" % port
    db = str(out_dir / ("%s.db" % tag))
    ckpt = str(out_dir / ("%s-ckpt.db" % tag))
    trace = str(out_dir / ("%s-trace.jsonl" % tag))
    cmd = [sys.executable, str(ROOT / "scripts" / "run_demo.py"),
           "--host", "127.0.0.1", "--port", str(port),
           "--db", db, "--ckpt", ckpt, "--trace", trace,
           "--credential-file", str(cred), "--model", model,
           "--rag-source", "none"]
    log = open(str(out_dir / ("%s-server.log" % tag)), "w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=log,
                            stderr=subprocess.STDOUT, env=isolated_env())
    ok, info = wait_ready(base, proc)
    return {"proc": proc, "log": log, "base": base, "db": db, "ckpt": ckpt,
            "trace": trace, "ready": ok, "health": info, "cmd": cmd}


def stop_server(srv):
    """必须真的停掉子进程，否则端口与 SQLite 句柄会留在后台。"""
    proc = srv.get("proc")
    try:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
    finally:
        try:
            srv["log"].close()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------
# SQL 读回：唯一可信的事实来源
# ----------------------------------------------------------------------
def counts(db_path):
    """读核心库里的困难数与审计数；库不存在时返回 None（表示「读不到」）。

    注意这里**不返回 0**：读不到和读到 0 行是两件事。前者是环境坏了，
    后者是「确实没写入」。把两者混成 0 会让断言误判为通过。
    """
    if not os.path.exists(db_path):
        return None
    c = sqlite3.connect(db_path)
    try:
        diff = c.execute("select count(*) from difficulty_records").fetchone()[0]
        audit = c.execute("select count(*) from audit_records").fetchone()[0]
        return {"difficulty": diff, "audit": audit}
    except sqlite3.Error as exc:
        return {"error": type(exc).__name__}
    finally:
        c.close()


def difficulty_rows(db_path):
    """把困难表读成行，用于和 HTTP 读回交叉比对。"""
    if not os.path.exists(db_path):
        return []
    c = sqlite3.connect(db_path)
    try:
        return [{"record_id": r[0], "status": r[1], "training_run_id": r[2]}
                for r in c.execute("select record_id, status, training_run_id "
                                   "from difficulty_records order by record_id")]
    except sqlite3.Error:
        return []
    finally:
        c.close()


def booking_facts(db_path, bus_path):
    """预约 / 审计 / 使用记录的完整读回。"""
    out = {"core_db": os.path.basename(db_path),
           "biz_db": os.path.basename(bus_path)}
    if os.path.exists(db_path):
        c = sqlite3.connect(db_path)
        try:
            out["difficulty_records"] = c.execute(
                "select count(*) from difficulty_records").fetchone()[0]
            out["difficulty_rows"] = difficulty_rows(db_path)
            out["audit_records"] = c.execute(
                "select count(*) from audit_records").fetchone()[0]
            out["audit_actions"] = [r[0] for r in c.execute(
                "select distinct action from audit_records order by action")]
        except sqlite3.Error as exc:
            out["core_error"] = type(exc).__name__
        finally:
            c.close()
    else:
        out["core_missing"] = True

    if os.path.exists(bus_path):
        b = sqlite3.connect(bus_path)
        try:
            out["bookings_total"] = b.execute(
                "select count(*) from bookings").fetchone()[0]
            out["bookings_by_status"] = [list(r) for r in b.execute(
                "select status, count(*) from bookings group by status order by status")]
            out["booking_rows"] = [list(r) for r in b.execute(
                "select booking_id, status, equipment_id, training_run_id "
                "from bookings order by booking_id")]
            out["booking_audit_actions"] = [list(r) for r in b.execute(
                "select action, count(*) from audit_bookings group by action order by action")]
            out["equipment_usage_total"] = b.execute(
                "select count(*) from equipment_usage").fetchone()[0]
            out["equipment_usage_rows"] = [list(r) for r in b.execute(
                "select usage_id, booking_id, training_run_id, status, source "
                "from equipment_usage order by usage_id")]
        except sqlite3.Error as exc:
            out["biz_error"] = type(exc).__name__
        finally:
            b.close()
    else:
        out["biz_missing"] = True
    return out


def _same_counts(before, after, expect_delta):
    """比较两次计数；读不到（None）一律算不通过。"""
    if not before or not after or "error" in before or "error" in after:
        return False, "counts unavailable: %r -> %r" % (before, after)
    d = after["difficulty"] - before["difficulty"]
    a = after["audit"] - before["audit"]
    ok = (d, a) == expect_delta
    return ok, "delta difficulty=%+d audit=%+d (expected %+d/%+d)" % (
        d, a, expect_delta[0], expect_delta[1])


# ----------------------------------------------------------------------
# 1) 学生 Agent 正式流程：查询 -> 提案 -> 人工确认 -> 单事务写入 -> 读回
# ----------------------------------------------------------------------
def student_chain(base, db, checks, fp=""):
    """走真实 HTTP 的学生主链；每步都用 SQL 计数与 HTTP 读回做断言。

    断言设计（对应返工第 1 条）：
      query    : HTTP 200 + route_meta.router_kind=real_model + 上游 200
      propose  : HTTP 200 + 上游 200 + 触发 HUMAN_CONFIRM_REQUIRED + SQL 计数**不变**
                 （提案绝不能写库，这是「人工确认」这条安全线的前提）
      confirm  : HTTP 200 + 服务端 created=true + SQL 困难与审计**各增一**
      readback : HTTP 200 + 读回的 record_id 与 SQL 里的行**完全一致**

    为什么不再从顶层 status/record_id 取 ID：那两个字段实测为空。
    空字段取出来的 None 会让「有没有写入」变成永远无法证伪的断言。
    """
    steps = []
    run_id = "TR-SYN-A"

    # ---- 基线：提案之前库里有几行 ----
    c0 = counts(db)
    checks.add("sql.readable_before_proposal",
               c0 is not None and "error" not in (c0 or {}),
               "counts=%r" % (c0,))

    # ---- 步骤 1：只读查询（模型决定走只读工具）----
    st, obj = http("POST", base + "/api/agent/turn", STUDENT,
                   {"mode": "start", "thread_id": "rm-q1",
                    "message": "今天要做什么任务"})
    rm = route_meta(obj)
    steps.append({"step": "query", "endpoint": "POST /api/agent/turn",
                  "http_status": st, "route_meta": rm,
                  "intent": obj.get("intent"),
                  "answer_present": bool(obj.get("answer")),
                  "answer_head": str(obj.get("answer") or "")[:120]})
    checks.add("query.http_200", st == 200, "status=%s" % st)
    checks.add("query.router_real_model",
               rm.get("router_kind") == "real_model",
               "router_kind=%r" % rm.get("router_kind"))
    checks.add("query.upstream_200", rm.get("http_status") == 200,
               "upstream=%r" % rm.get("http_status"))
    checks.add("query.not_degraded", rm.get("degraded") is False,
               "degraded=%r" % rm.get("degraded"))
    checks.add("query.has_answer", bool(obj.get("answer")),
               "answer=%r" % str(obj.get("answer") or "")[:80])
    # 指纹只在真实调用的 route_meta 里；它必须等于本地算出的指纹。
    checks.add("query.route_meta_fingerprint_matches",
               rm.get("key_fingerprint") == fp,
               "route_meta=%r local=%r" % (rm.get("key_fingerprint"), fp))

    # ---- 步骤 2：提案（必须触发人工确认中断，且不写库）----
    st2, obj2 = http("POST", base + "/api/agent/turn", STUDENT,
                     {"mode": "start", "thread_id": "rm-p1",
                      "message": "第二步还不会，帮我记录一下困难"})
    iv = obj2.get("interrupt_value") or {}
    rm2 = route_meta(obj2)
    c1 = counts(db)
    steps.append({"step": "propose", "endpoint": "POST /api/agent/turn",
                  "http_status": st2, "route_meta": rm2,
                  "intent": obj2.get("intent"),
                  "interrupt_kind": iv.get("kind"),
                  "operation_id": iv.get("operation_id"),
                  "proposal_id": iv.get("proposal_id"),
                  "sql_before": c0, "sql_after": c1})
    checks.add("propose.http_200", st2 == 200, "status=%s" % st2)
    checks.add("propose.router_real_model",
               rm2.get("router_kind") == "real_model",
               "router_kind=%r" % rm2.get("router_kind"))
    checks.add("propose.upstream_200", rm2.get("http_status") == 200,
               "upstream=%r" % rm2.get("http_status"))
    checks.add("propose.not_degraded", rm2.get("degraded") is False,
               "degraded=%r" % rm2.get("degraded"))
    checks.add("propose.route_meta_fingerprint_matches",
               rm2.get("key_fingerprint") == fp,
               "route_meta=%r local=%r" % (rm2.get("key_fingerprint"), fp))
    checks.add("propose.interrupt_is_human_confirm",
               iv.get("kind") == "HUMAN_CONFIRM_REQUIRED",
               "kind=%r" % iv.get("kind"))
    checks.add("propose.has_operation_id", bool(iv.get("operation_id")),
               "operation_id=%r" % iv.get("operation_id"))
    ok, det = _same_counts(c0, c1, (0, 0))
    checks.add("propose.writes_nothing", ok, det)

    # ---- 步骤 3：人工确认（同一 thread 恢复，单事务写入）----
    st3, obj3 = http("POST", base + "/api/agent/turn", STUDENT,
                     {"mode": "resume", "thread_id": "rm-p1",
                      "confirm_action": "CONFIRM"})
    rm3 = route_meta(obj3)
    c2 = counts(db)
    steps.append({"step": "confirm", "endpoint": "POST /api/agent/turn",
                  "http_status": st3, "route_meta": rm3,
                  "intent": obj3.get("intent"),
                  "created": obj3.get("created"),
                  "readback_found": obj3.get("readback_found"),
                  "difficulty_count": obj3.get("difficulty_count"),
                  "audit_count": obj3.get("audit_count"),
                  "sql_before": c1, "sql_after": c2})
    checks.add("confirm.http_200", st3 == 200, "status=%s" % st3)
    checks.add("confirm.reuses_proposal_route", bool(rm2) and rm3 == rm2,
               "resume route metadata matches the proposal checkpoint")
    ok, det = _same_counts(c1, c2, (1, 1))
    checks.add("confirm.writes_one_difficulty_and_one_audit", ok, det)
    checks.add("confirm.server_reports_created", obj3.get("created") is True,
               "created=%r" % obj3.get("created"))
    checks.add("confirm.readback_found", obj3.get("readback_found") is True,
               "readback_found=%r" % obj3.get("readback_found"))
    # 服务端自报的计数必须与 SQL 实测一致，否则响应在骗人。
    if c2 and "error" not in c2:
        checks.add("confirm.self_reported_counts_match_sql",
                   obj3.get("difficulty_count") == c2["difficulty"]
                   and obj3.get("audit_count") == c2["audit"],
                   "reported=(%r,%r) sql=(%r,%r)" % (
                       obj3.get("difficulty_count"), obj3.get("audit_count"),
                       c2["difficulty"], c2["audit"]))

    # ---- 步骤 4：读回（学生自报记录应能被自己看到，且与 SQL 一致）----
    st4, obj4 = http("GET", base + "/api/my/records", STUDENT)
    http_ids = [r.get("record_id") for r in (obj4.get("records") or [])]
    sql_rows = difficulty_rows(db)
    sql_ids = [r["record_id"] for r in sql_rows]
    steps.append({"step": "readback", "endpoint": "GET /api/my/records",
                  "http_status": st4, "route_meta": route_meta(obj4),
                  "count": obj4.get("count"),
                  "training_run_id": obj4.get("training_run_id"),
                  "http_record_ids": http_ids[:5],
                  "sql_record_ids": sql_ids[:5]})
    checks.add("readback.http_200", st4 == 200, "status=%s" % st4)
    checks.add("readback.returns_one_record", obj4.get("count") == 1,
               "count=%r" % obj4.get("count"))
    checks.add("readback.http_ids_equal_sql_ids",
               sorted(x for x in http_ids if x) == sorted(sql_ids),
               "http=%r sql=%r" % (http_ids, sql_ids))
    checks.add("readback.record_belongs_to_student_run",
               any(r["training_run_id"] == run_id for r in sql_rows),
               "run_id=%s rows=%r" % (run_id, sql_rows[:3]))
    return steps


# ----------------------------------------------------------------------
# 2) 预约 / 审批 / 使用：真实业务主线（HTTP + SQL）
# ----------------------------------------------------------------------
def booking_chain(base, db, checks):
    """学生预约 -> 教师审批 -> 开工（同事务写使用记录）。

    这条链**不由模型驱动**（Agent 工具集里没有预约工具），它验证的是
    「模型之外的产品主线仍然完整」。回执里必须如实这样写，不能混为一谈。
    """
    out = {}
    bus = db + "-bus.db"
    before = booking_facts(db, bus)

    st, obj = http("POST", base + "/api/booking/resource_create", STUDENT,
                   {"operation_id": "OP-RM-ACC-CREATE",
                    "resource_id": "EQ-SYN-BUS-001",
                    "date": "2027-03-01", "start": "08:00", "end": "10:00",
                    "purpose": "真实模型收口验收"})
    bid = ((obj.get("result") or {}).get("record_id")) or ""
    out["create"] = {"http_status": st, "booking_id": bid,
                     "status": (obj.get("result") or {}).get("status"),
                     "fail_code": obj.get("fail_code"),
                     "message": str(obj.get("message") or "")[:200]}
    checks.add("booking.create_http_200", st == 200,
               "status=%s body=%r" % (st, out["create"]["message"]))
    checks.add("booking.create_returns_pending",
               out["create"]["status"] == "pending",
               "status=%r" % out["create"]["status"])

    st, obj = http("POST", base + "/api/booking/approve", TEACHER,
                   {"booking_id": bid, "decision": "approved"})
    out["approve"] = {"http_status": st,
                      "status": (obj.get("result") or {}).get("status"),
                      "fail_code": obj.get("fail_code"),
                      "message": str(obj.get("message") or "")[:200]}
    checks.add("booking.approve_http_200", st == 200,
               "status=%s body=%r" % (st, out["approve"]["message"]))
    checks.add("booking.approve_transitions_to_approved",
               out["approve"]["status"] == "approved",
               "status=%r" % out["approve"]["status"])

    st, obj = http("POST", base + "/api/booking/start", STUDENT,
                   {"operation_id": "OP-RM-ACC-START", "booking_id": bid,
                    "training_run_id": "TR-RM-ACCEPT"})
    out["start"] = {"http_status": st,
                    "status": (obj.get("result") or {}).get("status"),
                    "fail_code": obj.get("fail_code"),
                    "message": str(obj.get("message") or "")[:200]}
    checks.add("booking.start_http_200", st == 200,
               "status=%s body=%r" % (st, out["start"]["message"]))
    checks.add("booking.start_transitions_to_in_use",
               out["start"]["status"] == "in_use",
               "status=%r" % out["start"]["status"])

    st, obj = http("GET", base + "/api/booking/detail?booking_id=" + bid, TEACHER)
    audits = obj.get("audits") or []
    out["detail"] = {"http_status": st,
                     "status": (obj.get("booking") or {}).get("status"),
                     "audit_actions": [a.get("action") for a in audits]}
    checks.add("booking.detail_http_200", st == 200, "status=%s" % st)
    checks.add("booking.detail_shows_in_use",
               out["detail"]["status"] == "in_use",
               "status=%r" % out["detail"]["status"])

    after = booking_facts(db, bus)
    out["sql_before"] = {"bookings": before.get("bookings_total"),
                         "usage": before.get("equipment_usage_total")}
    out["sql_after"] = {"bookings": after.get("bookings_total"),
                        "usage": after.get("equipment_usage_total"),
                        "booking_rows": after.get("booking_rows"),
                        "usage_rows": after.get("equipment_usage_rows")}
    out["booking_id"] = bid

    # SQL 是唯一事实：预约必须真的多一行，且状态就是 in_use。
    checks.add("booking.sql_one_more_booking",
               (after.get("bookings_total") or 0) - (before.get("bookings_total") or 0) == 1,
               "before=%r after=%r" % (before.get("bookings_total"),
                                        after.get("bookings_total")))
    rows = after.get("booking_rows") or []
    checks.add("booking.sql_row_is_in_use",
               any(r[0] == bid and r[1] == "in_use" for r in rows),
               "rows=%r" % (rows,))
    checks.add("booking.sql_one_more_usage",
               (after.get("equipment_usage_total") or 0)
               - (before.get("equipment_usage_total") or 0) == 1,
               "before=%r after=%r" % (before.get("equipment_usage_total"),
                                        after.get("equipment_usage_total")))
    usage = after.get("equipment_usage_rows") or []
    checks.add("booking.usage_row_bound_to_booking",
               any(u[1] == bid for u in usage),
               "usage=%r" % (usage,))
    # 审计链必须三种动作都有——只有状态没有审计，等于无法追溯。
    actions = dict((a, c) for a, c in (after.get("booking_audit_actions") or []))
    checks.add("booking.audit_has_create_approve_start",
               actions.get("CREATE_BOOKING_PENDING") == 1
               and actions.get("APPROVE_BOOKING") == 1
               and actions.get("START_TRAINING") == 1,
               "audit=%r" % (actions,))
    return out


# ----------------------------------------------------------------------
# 3) 真实故障：无效密钥 401（真实 HTTP，非桩）
# ----------------------------------------------------------------------
def failure_case(cred, out_dir, model, checks):
    """用一份**语法合法但值无效**的凭据启动服务，看降级是否如实。"""
    bad = out_dir / "bad-cred"
    bad.mkdir(parents=True, exist_ok=True)
    badfile = bad / "bad-credentials.json"
    # 注意：这是一个假 key，不是真密钥的任何截断。
    badfile.write_text(json.dumps({"version": 1, "providers": {"deepseek": {
        "api_key": "sk-invalid-acceptance-0000"}}}), encoding="utf-8")

    srv = start_server(badfile, out_dir, model, "bad")
    result = {"server_ready": srv["ready"], "health_router_mode": None}
    try:
        checks.add("failure.server_starts_with_bad_key", srv["ready"],
                   "health=%r" % (str(srv["health"])[:120],))
        if not srv["ready"]:
            result["error"] = str(srv["health"])[:200]
            return result
        result["health_router_mode"] = (srv["health"] or {}).get("router_mode")
        before = counts(srv["db"])
        st, obj = http("POST", srv["base"] + "/api/agent/turn", STUDENT,
                       {"mode": "start", "thread_id": "rm-bad-1",
                        "message": "今天要做什么任务"})
        after = counts(srv["db"])
        rm = route_meta(obj)
        result.update({
            "http_status": st,
            "route_meta": rm,
            "router_kind": rm.get("router_kind"),
            "upstream_http_status": rm.get("http_status"),
            "degraded": rm.get("degraded"),
            "reason_head": str(rm.get("reason") or "")[:160],
            "intent_after_failure": obj.get("intent"),
            "router_degraded_flag": obj.get("router_degraded"),
            "failure_kind": obj.get("failure_kind"),
            "sql_before": before,
            "sql_after": after,
        })
        # 降级必须**如实**：上游 401、标记 degraded、意图不猜。
        checks.add("failure.upstream_401", rm.get("http_status") == 401,
                   "upstream=%r" % rm.get("http_status"))
        checks.add("failure.degraded_flag_true", rm.get("degraded") is True,
                   "degraded=%r" % rm.get("degraded"))
        checks.add("failure.response_says_degraded",
                   obj.get("router_degraded") is True,
                   "router_degraded=%r" % obj.get("router_degraded"))
        checks.add("failure.failure_kind_router_degraded",
                   obj.get("failure_kind") == "ROUTER_DEGRADED",
                   "failure_kind=%r" % obj.get("failure_kind"))
        checks.add("failure.intent_not_guessed",
                   obj.get("intent") == "UNKNOWN",
                   "intent=%r" % obj.get("intent"))
        ok, det = _same_counts(before, after, (0, 0))
        checks.add("failure.writes_nothing_on_401", ok, det)

        st2, obj2 = http("GET", srv["base"] + "/api/my/records", STUDENT)
        result["records_after_failure"] = obj2.get("count")
        checks.add("failure.student_sees_no_record",
                   obj2.get("count") == 0,
                   "count=%r" % obj2.get("count"))
    finally:
        stop_server(srv)
    return result


# ----------------------------------------------------------------------
# 4) 预约中断恢复：写入中途故障后，协调层必须收敛到同一份回执
# ----------------------------------------------------------------------
def booking_recovery(cred, out_dir, checks):
    """发布计划 -> 第一笔预约后崩溃 -> 重放收敛。

    用进程内调用而非 HTTP：故障注入点 fault="after_first_booking" 是协调层
    的测试钩子，没有对应 HTTP 入口。它验证的是**协调层**在真实模型配置下
    仍能幂等收敛，与 HTTP 主链互补，不能互相替代。

    隔离要求：父进程必须已经清掉 V2_PG_*（见 isolate_pg_in_process），
    否则这里会连到真库上做故障注入——那是不可接受的。
    """
    from src.api.app import V2Application
    from src.agent.model_router import RealModelRouter
    from src.contracts import (
        CreateLessonInput, CreateTaskInput, PlanDecisionInput, PlanRevisionInput,
        TrustedContext,
    )
    from src.contracts.enums import Role
    from src.persistence.seed import SYN
    from src.teaching.lesson import LessonService
    from src.teaching.plan import CreatePlanInput, PlanService
    from src.teaching.plan_publish import PlanPublishCoordinator
    from src.tasks.publish import PublishService

    # 每次都在**新建子目录**里跑；不复用、不删除任何既有文件。
    d = out_dir / ("recovery-" + time.strftime("%H%M%S"))
    d.mkdir(parents=True, exist_ok=False)
    db = str(d / "core.db")
    ckpt = str(d / "ckpt.db")
    trace = str(d / "trace.jsonl")

    app = V2Application(db, ckpt, trace,
                        router_factory=lambda: RealModelRouter(
                            str(cred), model="deepseek-flash"),
                        rag_source="none")

    C1 = SYN["class_1"]
    t = TrustedContext.from_session(SYN["teacher"], Role.TEACHER, SYN["tenant"],
                                    [C1], "TRC-RM-REC", "REQ-RM-REC")
    lessons = LessonService(app.Session)
    pub = PublishService(app.Session)
    plans = PlanService(app.Session)
    tree = getattr(app.extended, "resource_tree", None)
    coord = PlanPublishCoordinator(app.Session, tree, lessons,
                                  publish_service=pub)

    lesson = lessons.create_lesson(t, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="RM recovery",
        lesson_title="Real model recovery", sequence_no=41))
    draft = pub.create_task(t, CreateTaskInput(
        class_id=C1, title="RM recovery task",
        goal="Recover under the real router",
        steps=[{"title": "Check", "detail": "Inspect"}]),
        operation_id="OP-RM-REC-DRAFT")
    pid = plans.create_plan(t, CreatePlanInput(
        lesson_id=lesson["lesson_id"]))["plan_id"]
    plans.append_revision(t, pid, PlanRevisionInput(
        lesson_id=lesson["lesson_id"],
        task_version_id=draft["task_version_id"],
        summary="two holds",
        resource_holds=[
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-02-01",
             "start": "08:00", "end": "10:00"},
            {"resource_id": "EQ-SYN-BUS-001", "date": "2027-02-01",
             "start": "14:00", "end": "16:00"}]))
    dec = plans.decide(t, pid, PlanDecisionInput(revision_no=1,
                                                decision="approve"))
    op = "OP-RM-RECOVERY"
    err = None
    try:
        coord.publish_approved_revision(t, pid, 1,
                                        decision_id=dec["decision_id"],
                                        operation_id=op,
                                        fault="after_first_booking")
    except Exception as exc:  # noqa: BLE001 - 故障是预期的
        err = type(exc).__name__
    before = coord.get_receipt(t, op)
    healed = coord.reconcile(t, op)
    again = coord.reconcile(t, op)
    before_ids = sorted(before.get("booking_ids") or [])
    healed_ids = sorted(healed.get("booking_ids") or [])
    again_ids = sorted(again.get("booking_ids") or [])
    out = {
        "interrupted": err,
        "before_status": before.get("status"),
        "before_bookings": len(before_ids),
        "after_status": healed.get("status"),
        "after_bookings": len(healed_ids),
        "repeat_identical": again_ids == healed_ids,
        "published_task_version_id": healed.get("published_task_version_id"),
        "db": db,
    }
    out["sql"] = booking_facts(db, db + "-bus.db")

    checks.add("recovery.fault_was_injected", err is not None,
               "interrupted=%r" % err)
    checks.add("recovery.receipt_partial_before",
               before.get("status") == "partial",
               "status=%r" % before.get("status"))
    checks.add("recovery.only_first_booking_before", len(before_ids) == 1,
               "ids=%r" % (before_ids,))
    checks.add("recovery.converges_to_committed",
               healed.get("status") == "committed",
               "status=%r" % healed.get("status"))
    checks.add("recovery.both_bookings_after", len(healed_ids) == 2,
               "ids=%r" % (healed_ids,))
    checks.add("recovery.repeat_is_identical", again_ids == healed_ids,
               "again=%r healed=%r" % (again_ids, healed_ids))
    checks.add("recovery.publishes_task_version",
               bool(healed.get("published_task_version_id")),
               "tv=%r" % healed.get("published_task_version_id"))
    # SQL 必须与回执一致：库里就是两笔 pending 预约。
    sql = out["sql"]
    checks.add("recovery.sql_has_two_bookings",
               sql.get("bookings_total") == 2,
               "total=%r" % sql.get("bookings_total"))
    return out


# ----------------------------------------------------------------------
# 5) 密钥泄漏自查：证据目录里绝不能出现密钥值
# ----------------------------------------------------------------------
def secret_scan(secret, roots):
    """在证据目录里全文检索密钥值（含其 16 字符片段）。"""
    needles = set()
    if secret and len(secret) >= 8:
        needles.add(secret)
        needles.add(secret[:16])
        needles.add(secret[-16:])
    markers = [needle.encode() for needle in needles]
    overlap = max(map(len, markers), default=1) - 1
    hits = []
    unreadable = 0
    scanned = 0
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            try:
                with p.open("rb") as fh:
                    tail = b""
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        blob = tail + chunk
                        if any(marker in blob for marker in markers):
                            hits.append(str(p))
                            break
                        tail = blob[-overlap:] if overlap else b""
            except OSError:
                unreadable += 1
                continue
            scanned += 1
    return {"files_scanned": scanned, "hits": hits, "unreadable": unreadable,
            "clean": not hits and not unreadable}


def fingerprint(cred_path):
    """只算密钥的 sha256 前 8 位；密钥本身立刻丢弃。"""
    from src.agent.model_router import load_cred
    key, base = load_cred(str(cred_path))
    fp = hashlib.sha256(key.encode()).hexdigest()[:8]
    return fp, base, key


def prepare_out_dir(raw):
    """准备**全新**输出目录；已有目录一律拒绝。

    为什么拒绝而不是覆盖：证据目录一旦被复用，旧报告会和新结果混在一起，
    「这次通过」就变成了无法证伪的说法。宁可让人换个目录，也不静默复用。

    返回 (out_dir, error)。error 非 None 表示拒绝，调用方必须非零退出。
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = Path(raw).resolve() if raw else (ROOT / "var" / ("realmodel-" + stamp))
    if out_dir.exists():
        if not out_dir.is_dir():
            return None, "output path exists and is not a directory: %s" % out_dir
        existing = list(out_dir.iterdir())
        if existing:
            return None, ("output dir is not empty (%d entries): %s; "
                          "refusing to reuse evidence" % (len(existing), out_dir))
        return None, "output dir already exists: %s; use a fresh path" % out_dir
    return out_dir, None


def write_report(out_dir, report):
    """先落盘再判断退出码——失败也要留下证据。"""
    path = out_dir / "report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


def finish_report(out_dir, report, checks, key, failure_exit=1):
    """Persist a sanitized report, verify it alongside the other evidence, and only then exit."""
    report["checks"] = checks.items
    payload = json.dumps(report, ensure_ascii=False)
    markers = {key, key[:16], key[-16:]} if len(key) >= 8 else set()
    leaked_in_report = False
    for marker in sorted(markers, key=len, reverse=True):
        escaped = json.dumps(marker, ensure_ascii=False)[1:-1]
        if escaped in payload:
            leaked_in_report = True
            payload = payload.replace(escaped, "[REDACTED]")
    report = json.loads(payload)
    path = write_report(out_dir, report)
    scan = secret_scan(key, [out_dir])
    clean = scan["clean"] and not leaked_in_report
    checks.add("evidence.no_credential_value", clean,
               "report_redacted=%s file_hits=%d unreadable=%d" % (
                   leaked_in_report, len(scan["hits"]), scan["unreadable"]))
    report["secret_scan"] = {
        "files_scanned": scan["files_scanned"], "hit_count": len(scan["hits"]),
        "unreadable": scan["unreadable"], "report_redacted": leaked_in_report,
        "clean": clean,
    }
    # The copied checks were sanitized before writing. Add only the new, safe scan result.
    report["checks"].append(checks.items[-1])
    report["check_summary"] = checks.summary()
    write_report(out_dir, report)
    print("report: %s" % path, flush=True)
    print("checks: %d/%d passed" % (report["check_summary"]["passed"],
                                    report["check_summary"]["total"]), flush=True)
    if checks.failed():
        print("FAILED CHECKS: " + ", ".join(c["name"] for c in checks.failed()), flush=True)
        return failure_exit
    print("ALL CHECKS PASSED", flush=True)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--credential-file", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--model", default="deepseek-flash")
    a = ap.parse_args()

    cred = Path(a.credential_file).resolve()
    if not cred.is_file():
        print("ERROR: credential file not found: %s" % cred, flush=True)
        return 2

    out_dir, err = prepare_out_dir(a.out)
    if err:
        print("ERROR: " + err, flush=True)
        return 2
    try:
        out_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        print("ERROR: output path was created by another process; use a fresh path", flush=True)
        return 2

    # 父进程隔离：协调层复测是进程内跑的，必须先把 PG 目标摘掉。
    removed_pg = isolate_pg_in_process()

    checks = Checks()
    fp, base_url, key = fingerprint(cred)
    report = {
        "task": "TRAININGOPS-REALMODEL / phase-1 A",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "credential_fingerprint": fp,
        "base_url": base_url,
        "model": a.model,
        "credential_format": "json:providers.deepseek.api_key",
        "out_dir": str(out_dir),
        "isolation": {
            "pg_env_removed_in_parent": removed_pg,
            "pg_env_removed_in_children": list(PG_VARS),
            "proxy_vars_removed": list(PROXY_VARS),
            "persistence": "SQLite only (fresh dirs, never reused)",
        },
    }

    srv = None
    try:
        srv = start_server(cred, out_dir, a.model, "main")
        report["server"] = {"ready": srv["ready"],
                            "health": srv["health"],
                            "launch": "scripts/run_demo.py (unified entry)"}
        checks.add("server.ready", srv["ready"],
                   "health=%r" % (str(srv["health"])[:160],))
        if not srv["ready"]:
            report["fatal"] = str(srv["health"])[:400]
            stop_server(srv)
            srv = None
            return finish_report(out_dir, report, checks, key, failure_exit=3)

        # 路由必须是真模型，不能悄悄回落到本地替身。
        health = srv["health"] or {}
        checks.add("server.router_mode_real_model",
                   health.get("router_mode") == "real_model",
                   "router_mode=%r" % health.get("router_mode"))
        rd = health.get("router_detail") or {}
        checks.add("server.model_is_requested",
                   rd.get("model_id") == a.model,
                   "model_id=%r" % rd.get("model_id"))
        # health 里**没有**指纹（只有 key_configured）；指纹只出现在每次
        # 真实调用返回的 route_meta 里。所以这里断言「密钥已配置」，
        # 指纹一致性放到每步 route_meta 上比对（见 _check_step_fingerprint）。
        checks.add("server.key_configured",
                   rd.get("key_configured") is True,
                   "key_configured=%r" % rd.get("key_configured"))

        print("[1/5] student agent chain over HTTP + SQL ...", flush=True)
        report["student_chain"] = student_chain(srv["base"], srv["db"],
                                               checks, fp)

        print("[2/5] booking -> approve -> start over HTTP + SQL ...", flush=True)
        report["booking_chain"] = booking_chain(srv["base"], srv["db"], checks)

        print("[3/5] sql readback (full) ...", flush=True)
        report["sql"] = booking_facts(srv["db"], srv["db"] + "-bus.db")
    except Exception as exc:  # Record transport and parsing failures alongside failed checks.
        checks.add("http_chain.completed", False, type(exc).__name__)
    finally:
        if srv is not None:
            stop_server(srv)
    if "sql" not in report:
        return finish_report(out_dir, report, checks, key)

    print("[4/5] booking interruption recovery ...", flush=True)
    try:
        report["booking_recovery"] = booking_recovery(cred, out_dir, checks)
    except Exception as exc:  # noqa: BLE001 - 恢复失败必须如实上报
        report["booking_recovery"] = {"error": type(exc).__name__,
                                      "message": str(exc)[:300]}
        checks.add("recovery.completed", False,
                   "%s: %s" % (type(exc).__name__, str(exc)[:200]))

    print("[5/5] real failure case (invalid key -> 401) ...", flush=True)
    try:
        report["failure_case"] = failure_case(cred, out_dir, a.model, checks)
    except Exception as exc:  # noqa: BLE001
        report["failure_case"] = {"error": type(exc).__name__,
                                  "message": str(exc)[:300]}
        checks.add("failure.completed", False,
                   "%s: %s" % (type(exc).__name__, str(exc)[:200]))

    # 故障场景自己的库也读一遍：失败不应产生业务写入。
    report["sql_after_failure"] = booking_facts(str(out_dir / "bad.db"),
                                                 str(out_dir / "bad.db") + "-bus.db")

    return finish_report(out_dir, report, checks, key)


if __name__ == "__main__":
    sys.exit(main())
