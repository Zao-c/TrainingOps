# -*- coding: utf-8 -*-
"""V2-D01-TASK-LIFECYCLE / Agent C：12 步真实 HTTP 端到端验收。

设计原则
--------
1. **真实 HTTP**：起真实 ThreadingHTTPServer（make_server），用 urllib 打真实端口，
   不走 app.dispatch 直调 —— 只有这样才能验证「路径解析 / 状态码 / 响应体」整条链路。
2. **真实 DB**：每轮用独立临时库（biz.db / ckpt.db / trace.jsonl），绝不碰
   assets/real/library.db。前后各取一次 sqlite 快照，逐步对比行数变化。
3. **身份只来自服务端**：所有请求只带 X-Session-Token，请求体绝不带身份字段。
4. **不伪造**：任何一步不达标就记 FAIL 并保留原始响应体，绝不写成"应该通过"。

12 步（任务书 §12 步覆盖）
--------------------------
  1  教师登录（服务端注入身份）
  2  教师选班级并创建教学任务（草稿）
  3  教师发布任务（draft -> published）
  4  重复发布必须 409 FAIL_VERSION_CONFLICT
  5  学生登录（学生甲 C1）
  6  学生看本班任务列表（只含 published）
  7  学生领取任务（首次 201）
  8  重复领取幂等（200 + created=false + 同一 run）
  9  开始实训并记录第 1 步进度
 10  提交训练结果
 11  查真实进度（三方 run_id 相等 + percent 由真实行算出）
 12  教师查看本班完成情况（脱敏 user_hash + 真实完成率）

附加攻击面断言（计入 0 FAIL，不占 12 步名额）
--------------------------------------------
  A1 学生乙跨班领取 C1 任务 -> 403 FAIL_AUTHZ（不能退化成 404）
  A2 未发布/不存在任务 -> 404 FAIL_NOT_FOUND（不能是 403）
  A3 学生调用教师发布接口 -> 403 FAIL_AUTHZ
  A4 请求体塞身份字段 -> 400 FAIL_SCHEMA + detail.also=FAIL_AUTHZ
  A5 无 token -> 403 FAIL_AUTHZ
  A6 响应体不得出现明文学号（U-SYN-A / U-SYN-B / U-SYN-T1）

用法
----
  .venv/Scripts/python.exe scripts/d01_e2e_12steps.py
输出
----
  reports/phase-05/d01-c-evidence/d01-e2e-12steps.json   全量结构化结果
  reports/phase-05/d01-c-evidence/d01-e2e-12steps.log    逐步 stdout
  reports/phase-05/d01-c-evidence/d01-db-snapshots.json  数据库前后快照
退出码：0 = 12/12 OK 且 0 FAIL；1 = 有失败
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ---------------------------------------------------------------------------
# V2-D04 兼容声明：本脚本验证的是 **D-01 的任务生命周期**，不是身份认证。
#
# 它用 demo token（demo-teacher-1 / demo-student-a）构造身份，因为那正是
# 该脚本写作时的身份来源。V2-D04 把认证默认模式改成了 real 之后，这些
# demo token 在 real 模式下会被 401 拒绝 —— 那不是 D-01 功能退化，
# 而是"脚本用的身份源已经不默认启用了"。
#
# 因此这里**显式**声明用 demo 模式：这是测试夹具的选择，不是产品放宽。
# 生产环境即使设了 demo 也会在启动闸门处直接失败（见 src/auth/config.py）。
# 真实认证链路由 scripts/d04_c_e2e.py / d04_c_security.py 独立验证。
# ---------------------------------------------------------------------------
os.environ.setdefault("V2_AUTH_MODE", "demo")
os.environ.pop("V2_ENV", None)

EVID = os.path.join(ROOT, "reports", "phase-05", "d01-c-evidence")
OUT_JSON = os.path.join(EVID, "d01-e2e-12steps.json")
OUT_LOG = os.path.join(EVID, "d01-e2e-12steps.log")
OUT_DB = os.path.join(EVID, "d01-db-snapshots.json")

TOK_TEACHER = "demo-teacher-1"
TOK_C1 = "demo-student-a"
TOK_C2 = "demo-student-b"

#: 响应体里绝不允许出现的明文身份（脱敏断言用）。
PLAIN_IDENTITIES = ("U-SYN-A", "U-SYN-B", "U-SYN-T1")

_LINES = []


def log(msg: str = "") -> None:
    print(msg)
    _LINES.append(msg)


class Client:
    """真实 loopback HTTP 客户端（urllib，无第三方依赖）。"""

    def __init__(self, base: str):
        self.base = base

    def call(self, path: str, token: str = "", method: str = "GET", body=None, timeout: int = 120):
        data = None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Session-Token"] = token
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = {"_raw": raw[:500]}
                ms = round((time.perf_counter() - t0) * 1000, 1)
                return {"status": resp.status, "body": payload, "ms": ms,
                        "raw_len": len(raw), "raw": raw}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {"_raw": raw[:500]}
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {"status": exc.code, "body": payload, "ms": ms,
                    "raw_len": len(raw), "raw": raw}
        except Exception as exc:  # noqa: BLE001
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {"status": None, "body": {"_error": type(exc).__name__ + ": " + str(exc)},
                    "ms": ms, "raw_len": 0, "raw": ""}


def db_snapshot(core_db: str, label: str) -> dict:
    """直读 SQLite 的真实行数 + 关键行（不是 ORM 缓存）。"""
    tables = ("published_tasks", "task_claims", "training_progress_events",
              "training_runs", "audit_records", "difficulty_records", "enrollments")
    out = {"label": label, "db": os.path.basename(core_db), "counts": {}, "rows": {}}
    con = sqlite3.connect(core_db)
    try:
        con.row_factory = sqlite3.Row
        for t in tables:
            try:
                out["counts"][t] = con.execute("select count(*) from " + t).fetchone()[0]
            except Exception as exc:  # noqa: BLE001
                out["counts"][t] = "ERR:" + type(exc).__name__
        # 关键行（脱敏：不 dump 明文 user_id 到证据里的"响应"部分，但 DB 证据保留事实）
        try:
            out["rows"]["task_claims"] = [dict(r) for r in con.execute(
                "select claim_id, user_id, class_id, task_version_id, training_run_id,"
                " status, submitted_at from task_claims order by id")]
        except Exception:
            out["rows"]["task_claims"] = []
        try:
            out["rows"]["published_tasks"] = [dict(r) for r in con.execute(
                "select task_id, task_version_id, published_task_id, class_id, status,"
                " version, published_at from published_tasks order by id")]
        except Exception:
            out["rows"]["published_tasks"] = []
        try:
            out["rows"]["progress_events"] = [dict(r) for r in con.execute(
                "select training_run_id, step_no, event from training_progress_events order by id")]
        except Exception:
            out["rows"]["progress_events"] = []
        try:
            out["rows"]["audit_actions"] = [dict(r) for r in con.execute(
                "select action, operation_id, actor_hash from audit_records order by id")]
        except Exception:
            out["rows"]["audit_actions"] = []
    finally:
        con.close()
    return out


class Recorder:
    def __init__(self):
        self.steps = []
        self.checks = []

    def step(self, no, name, entry, identity, expected, result, checks, extra=None):
        ok = all(bool(c.get("pass")) for c in checks) if checks else False
        rec = {
            "step": no, "name": name, "entry": entry, "identity": identity,
            "expected_status": expected,
            "actual_status": result.get("status"),
            "latency_ms": result.get("ms"),
            "status": "OK" if ok else "FAIL",
            "checks": checks,
            "response": result.get("body"),
        }
        if extra:
            rec["extra"] = extra
        self.steps.append(rec)
        log("\n[STEP %-3s] %s" % (no, name))
        log("  entry   : %s" % entry)
        log("  identity: %s" % identity)
        log("  http    : expected=%s actual=%s (%sms)" % (expected, result.get("status"), result.get("ms")))
        for c in checks:
            log("  check   : [%s] %s -> %s" % ("PASS" if c.get("pass") else "FAIL",
                                              c.get("name"), c.get("detail")))
        return ok

    def check(self, no, name, entry, identity, expected, result, checks, extra=None):
        ok = all(bool(c.get("pass")) for c in checks) if checks else False
        rec = {
            "check": no, "name": name, "entry": entry, "identity": identity,
            "expected_status": expected, "actual_status": result.get("status"),
            "status": "OK" if ok else "FAIL", "checks": checks,
            "response": result.get("body"),
        }
        if extra:
            rec["extra"] = extra
        self.checks.append(rec)
        log("\n[CHECK %-3s] %s" % (no, name))
        log("  http    : expected=%s actual=%s" % (expected, result.get("status")))
        for c in checks:
            log("  check   : [%s] %s -> %s" % ("PASS" if c.get("pass") else "FAIL",
                                              c.get("name"), c.get("detail")))
        return ok


def ck(name, ok, detail=""):
    return {"name": name, "pass": bool(ok), "detail": detail}


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    from src.api.app import V2Application, make_server

    tmp = tempfile.mkdtemp(prefix="d01_c_e2e_")
    core_db = os.path.join(tmp, "biz.db")
    app = V2Application(core_db, os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    c = Client(base)
    rec = Recorder()

    snap_before = db_snapshot(core_db, "before")
    log("=" * 78)
    log("V2-D01 12 步真实 HTTP E2E（Agent C 独立验收）")
    log("base_url: %s" % base)
    log("isolated core db: %s" % core_db)
    log("db_before: %s" % json.dumps(snap_before["counts"], ensure_ascii=False))
    log("=" * 78)

    failures = 0
    task_id = ""
    task_version_id = ""
    claim_run = ""
    claim_id = ""
    progress_run = ""

    try:
        # ---------------- 1 教师登录 ----------------
        r = c.call("/api/session", TOK_TEACHER)
        rec.step(1, "教师登录（服务端注入身份）", "GET /api/session", "teacher",
                 200, r, [
                     ck("status==200", r["status"] == 200, r["status"]),
                     ck("identity.role==teacher", (r["body"] or {}).get("identity", {}).get("role") == "teacher",
                        (r["body"] or {}).get("identity")),
                     ck("class_scope 含 C1-SYN", "C1-SYN" in ((r["body"] or {}).get("identity", {}) or {}).get("class_scope_ids", []),
                        (r["body"] or {}).get("identity", {}).get("class_scope_ids")),
                     ck("不含明文 user_id", "U-SYN-T1" not in (r["raw"] or ""), "raw scan"),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 2 选班级 + 创建任务 ----------------
        create_body = {
            "class_id": "C1-SYN",
            "course_code": "ROB-OFL",
            "title": "D01 E2E：离线编程第三步轨迹优化",
            "goal": "在仿真软件中完成轨迹优化并导出可执行程序",
            "steps": [{"title": "读取任务书", "detail": "确认工件坐标系"},
                      {"title": "轨迹规划", "detail": "绘制路径"},
                      {"title": "轨迹优化", "detail": "减少空行程"},
                      {"title": "提交结果", "detail": "导出程序"}],
            "requirements": "必须通过碰撞检测",
            "deadline": "2026-12-01",
        }
        r = c.call("/api/teacher/tasks", TOK_TEACHER, "POST", create_body)
        b = r["body"] or {}
        task_id = b.get("task_id") or ""
        rec.step(2, "教师选班级并创建教学任务（草稿）", "POST /api/teacher/tasks", "teacher",
                 201, r, [
                     ck("status==201", r["status"] == 201, r["status"]),
                     ck("task_id 非空", bool(task_id), task_id),
                     ck("status==draft", b.get("status") == "draft", b.get("status")),
                     ck("class_id==C1-SYN", b.get("class_id") == "C1-SYN", b.get("class_id")),
                     ck("steps 数量==4", len(b.get("steps") or []) == 4, len(b.get("steps") or [])),
                     ck("created==true", b.get("created") is True, b.get("created")),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # 2b 教师任务列表（验证草稿可见）
        r = c.call("/api/teacher/tasks?class_id=C1-SYN", TOK_TEACHER)
        b = r["body"] or {}
        ids = [t.get("task_id") for t in (b.get("tasks") or [])]
        rec.step("2b", "教师查看本班任务列表（含草稿）", "GET /api/teacher/tasks?class_id=C1-SYN",
                 "teacher", 200, r, [
                     ck("status==200", r["status"] == 200, r["status"]),
                     ck("列表含刚创建的 task_id", task_id in ids, ids[:6]),
                     ck("count>=1", int(b.get("count") or 0) >= 1, b.get("count")),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 3 发布 ----------------
        r = c.call("/api/teacher/tasks/%s/publish" % task_id, TOK_TEACHER, "POST", {})
        b = r["body"] or {}
        task_version_id = b.get("task_version_id") or ""
        rec.step(3, "教师发布任务（draft -> published）",
                 "POST /api/teacher/tasks/{task_id}/publish", "teacher", 201, r, [
                     ck("status==201", r["status"] == 201, r["status"]),
                     ck("task_version_id 非空", bool(task_version_id), task_version_id),
                     ck("published_task_id 非空", bool(b.get("published_task_id")), b.get("published_task_id")),
                     ck("status==published", b.get("status") == "published", b.get("status")),
                     ck("published_at 非空", bool(b.get("published_at")), b.get("published_at")),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 4 重复发布 409 ----------------
        r = c.call("/api/teacher/tasks/%s/publish" % task_id, TOK_TEACHER, "POST", {})
        b = r["body"] or {}
        rec.step(4, "重复发布必须 409 FAIL_VERSION_CONFLICT",
                 "POST /api/teacher/tasks/{task_id}/publish (2nd)", "teacher", 409, r, [
                     ck("status==409", r["status"] == 409, r["status"]),
                     ck("fail_code==FAIL_VERSION_CONFLICT",
                        b.get("fail_code") == "FAIL_VERSION_CONFLICT", b.get("fail_code")),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 5 学生登录 ----------------
        r = c.call("/api/session", TOK_C1)
        b = r["body"] or {}
        rec.step(5, "学生登录（学生甲 C1，服务端注入身份）", "GET /api/session", "student C1",
                 200, r, [
                     ck("status==200", r["status"] == 200, r["status"]),
                     ck("role==student", (b.get("identity") or {}).get("role") == "student",
                        (b.get("identity") or {}).get("role")),
                     ck("scope==[C1-SYN]", (b.get("identity") or {}).get("class_scope_ids") == ["C1-SYN"],
                        (b.get("identity") or {}).get("class_scope_ids")),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 6 学生看本班任务 ----------------
        r = c.call("/api/student/tasks", TOK_C1)
        b = r["body"] or {}
        tasks = b.get("tasks") or []
        tvs = [t.get("task_version_id") for t in tasks]
        statuses = sorted({t.get("status") for t in tasks})
        rec.step(6, "学生看本班已发布任务列表", "GET /api/student/tasks", "student C1", 200, r, [
                     ck("status==200", r["status"] == 200, r["status"]),
                     ck("含刚发布的 task_version_id", task_version_id in tvs, tvs[:6]),
                     ck("全部为 published", statuses == ["published"], statuses),
                     ck("不含明文学号", not any(p in (r["raw"] or "") for p in PLAIN_IDENTITIES), "raw scan"),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 7 领取 ----------------
        r = c.call("/api/student/tasks/%s/claim" % task_version_id, TOK_C1, "POST", {})
        b = r["body"] or {}
        claim_id = b.get("claim_id") or ""
        claim_run = b.get("training_run_id") or ""
        rec.step(7, "学生领取任务（首次领取）",
                 "POST /api/student/tasks/{tv}/claim", "student C1", 201, r, [
                     ck("status==201", r["status"] == 201, r["status"]),
                     ck("claim_id 非空", bool(claim_id), claim_id),
                     ck("training_run_id 非空", bool(claim_run), claim_run),
                     ck("created==true", b.get("created") is True, b.get("created")),
                     ck("status==claimed", b.get("status") == "claimed", b.get("status")),
                     ck("class_id==C1-SYN", b.get("class_id") == "C1-SYN", b.get("class_id")),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 8 重复领取幂等 ----------------
        snap_after_claim = db_snapshot(core_db, "after_claim")
        r = c.call("/api/student/tasks/%s/claim" % task_version_id, TOK_C1, "POST", {})
        b = r["body"] or {}
        snap_after_reclaim = db_snapshot(core_db, "after_reclaim")
        rec.step(8, "重复领取必须幂等（不产生第二个 TrainingRun/claim）",
                 "POST /api/student/tasks/{tv}/claim (2nd)", "student C1", 200, r, [
                     ck("status==200", r["status"] == 200, r["status"]),
                     ck("created==false", b.get("created") is False, b.get("created")),
                     ck("training_run_id 与首次相同", b.get("training_run_id") == claim_run,
                        "%s vs %s" % (b.get("training_run_id"), claim_run)),
                     ck("claim_id 与首次相同", b.get("claim_id") == claim_id,
                        "%s vs %s" % (b.get("claim_id"), claim_id)),
                     ck("DB task_claims 行数未增",
                        snap_after_reclaim["counts"].get("task_claims") == snap_after_claim["counts"].get("task_claims"),
                        "%s -> %s" % (snap_after_claim["counts"].get("task_claims"),
                                      snap_after_reclaim["counts"].get("task_claims"))),
                     ck("DB training_runs 行数未增",
                        snap_after_reclaim["counts"].get("training_runs") == snap_after_claim["counts"].get("training_runs"),
                        "%s -> %s" % (snap_after_claim["counts"].get("training_runs"),
                                      snap_after_reclaim["counts"].get("training_runs"))),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 9 开始实训 + 记录进度 ----------------
        snap_pre_progress = db_snapshot(core_db, "pre_progress")
        r = c.call("/api/student/tasks/%s/progress" % task_version_id, TOK_C1, "POST",
                   {"step_no": 1, "event": "step_done", "note": "E2E 第 1 步"})
        b = r["body"] or {}
        snap_post_progress = db_snapshot(core_db, "post_progress")
        rec.step(9, "开始实训并记录第 1 步进度",
                 "POST /api/student/tasks/{tv}/progress", "student C1", 201, r, [
                     ck("status==201", r["status"] == 201, r["status"]),
                     ck("step_no==1", b.get("step_no") == 1, b.get("step_no")),
                     ck("event==step_done", b.get("event") == "step_done", b.get("event")),
                     ck("created==true", b.get("created") is True, b.get("created")),
                     ck("training_run_id 与 claim 一致", b.get("training_run_id") == claim_run,
                        "%s vs %s" % (b.get("training_run_id"), claim_run)),
                     ck("DB 进度事件 +1",
                        snap_post_progress["counts"].get("training_progress_events", 0)
                        == snap_pre_progress["counts"].get("training_progress_events", 0) + 1,
                        "%s -> %s" % (snap_pre_progress["counts"].get("training_progress_events"),
                                      snap_post_progress["counts"].get("training_progress_events"))),
                     ck("DB 审计行同事务 +1",
                        snap_post_progress["counts"].get("audit_records", 0)
                        == snap_pre_progress["counts"].get("audit_records", 0) + 1,
                        "%s -> %s" % (snap_pre_progress["counts"].get("audit_records"),
                                      snap_post_progress["counts"].get("audit_records"))),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 10 提交 ----------------
        snap_pre_submit = db_snapshot(core_db, "pre_submit")
        r = c.call("/api/student/tasks/%s/submit" % task_version_id, TOK_C1, "POST", {})
        b = r["body"] or {}
        snap_post_submit = db_snapshot(core_db, "post_submit")
        rec.step(10, "学生提交训练结果", "POST /api/student/tasks/{tv}/submit",
                 "student C1", 201, r, [
                     ck("status==201", r["status"] == 201, r["status"]),
                     ck("status==submitted", b.get("status") == "submitted", b.get("status")),
                     ck("submitted_at 非空", bool(b.get("submitted_at")), b.get("submitted_at")),
                     ck("training_run_id 一致", b.get("training_run_id") == claim_run,
                        "%s vs %s" % (b.get("training_run_id"), claim_run)),
                     ck("DB 审计行同事务 +1",
                        snap_post_submit["counts"].get("audit_records", 0)
                        == snap_pre_submit["counts"].get("audit_records", 0) + 1,
                        "%s -> %s" % (snap_pre_submit["counts"].get("audit_records"),
                                      snap_post_submit["counts"].get("audit_records"))),
                     ck("DB claim 状态已落库 submitted",
                        any(x.get("status") == "submitted"
                            for x in (snap_post_submit["rows"].get("task_claims") or [])),
                        "task_claims.status"),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 11 查真实进度（三方 run 一致） ----------------
        r = c.call("/api/student/tasks/%s/progress" % task_version_id, TOK_C1)
        b = r["body"] or {}
        progress_run = b.get("training_run_id") or ""
        pct = b.get("percent")
        total = int(b.get("total_steps") or 0)
        done = int(b.get("completed_steps") or 0)
        # 同一时刻读权威 /api/progress（G3 修复后应与 claim run 一致）
        r2 = c.call("/api/progress", TOK_C1)
        b2 = (r2["body"] or {}).get("data") or {}
        legacy_run = b2.get("training_run_id") or ""
        legacy_text = str(b2.get("self_reported_progress") or "")
        rec.step(11, "查真实进度（三方 run_id 相等 + percent 由真实行算出）",
                 "GET /api/student/tasks/{tv}/progress + GET /api/progress", "student C1", 200, r, [
                     ck("status==200", r["status"] == 200, r["status"]),
                     ck("training_run_id == claim run", progress_run == claim_run,
                        "%s vs %s" % (progress_run, claim_run)),
                     ck("G3: /api/progress 的 run == claim run", legacy_run == claim_run,
                        "%s vs %s" % (legacy_run, claim_run)),
                     ck("completed_steps>=1", done >= 1, done),
                     ck("total_steps==4", total == 4, total),
                     ck("percent == completed*100//total",
                        pct == (done * 100 // total) if total else False,
                        "percent=%s expected=%s" % (pct, (done * 100 // total) if total else 0)),
                     ck("submitted==true", b.get("submitted") is True, b.get("submitted")),
                     ck("claim_status==submitted", b.get("claim_status") == "submitted", b.get("claim_status")),
                     ck("progress_text 不含旧硬编码「合成进度」",
                        "合成进度" not in str(b.get("progress_text") or ""), b.get("progress_text")),
                     ck("权威 /api/progress 文案不再是硬编码「已完成第 1 步」",
                        "已完成第 1 步" not in legacy_text, legacy_text),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ---------------- 12 教师看完成情况 ----------------
        r = c.call("/api/teacher/tasks/%s/completions" % task_id, TOK_TEACHER)
        b = r["body"] or {}
        rows = b.get("rows") or []
        hashes = [x.get("user_hash") for x in rows]
        rec.step(12, "教师查看本班完成情况（脱敏 user_hash + 真实完成率）",
                 "GET /api/teacher/tasks/{task_id}/completions", "teacher", 200, r, [
                     ck("status==200", r["status"] == 200, r["status"]),
                     ck("claimed_count>=1", int(b.get("claimed_count") or 0) >= 1, b.get("claimed_count")),
                     ck("submitted_count>=1", int(b.get("submitted_count") or 0) >= 1, b.get("submitted_count")),
                     ck("total_students>=1", int(b.get("total_students") or 0) >= 1, b.get("total_students")),
                     ck("completion_rate 为 int 0-100",
                        isinstance(b.get("completion_rate"), int) and 0 <= b.get("completion_rate") <= 100,
                        b.get("completion_rate")),
                     ck("completion_rate == submitted*100//total_students",
                        b.get("completion_rate") == (int(b.get("submitted_count") or 0) * 100
                                                     // max(int(b.get("total_students") or 1), 1)),
                        "rate=%s" % b.get("completion_rate")),
                     ck("rows 非空", bool(rows), len(rows)),
                     ck("每行 user_hash 为 12 位",
                        bool(hashes) and all(isinstance(h, str) and len(h) == 12 for h in hashes), hashes),
                     ck("响应全文不含明文学号",
                        not any(p in (r["raw"] or "") for p in PLAIN_IDENTITIES), "raw scan"),
                     ck("rows 已完成步骤为真实值", all(int(x.get("completed_steps") or 0) >= 1 for x in rows),
                        [x.get("completed_steps") for x in rows]),
                 ])
        if rec.steps[-1]["status"] != "OK":
            failures += 1

        # ================= 附加攻击面 =================
        # A1 跨班领取 -> 403（不能退化成 404）
        r = c.call("/api/student/tasks/%s/claim" % task_version_id, TOK_C2, "POST", {})
        b = r["body"] or {}
        rec.check("A1", "学生乙跨班领取 C1 任务 -> 403 FAIL_AUTHZ",
                  "POST /api/student/tasks/{tv}/claim", "student C2", 403, r, [
                      ck("status==403（不是 404）", r["status"] == 403, r["status"]),
                      ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ", b.get("fail_code")),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A2 未发布/不存在 -> 404（不能是 403）
        r = c.call("/api/student/tasks/TV-NOT-EXIST-9999/claim", TOK_C1, "POST", {})
        b = r["body"] or {}
        rec.check("A2", "领取不存在/未发布任务 -> 404 FAIL_NOT_FOUND",
                  "POST /api/student/tasks/TV-NOT-EXIST-9999/claim", "student C1", 404, r, [
                      ck("status==404（不是 403）", r["status"] == 404, r["status"]),
                      ck("fail_code==FAIL_NOT_FOUND", b.get("fail_code") == "FAIL_NOT_FOUND", b.get("fail_code")),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A3 学生调教师接口 -> 403
        r = c.call("/api/teacher/tasks/%s/publish" % task_id, TOK_C1, "POST", {})
        b = r["body"] or {}
        rec.check("A3", "学生调用教师发布接口 -> 403 FAIL_AUTHZ",
                  "POST /api/teacher/tasks/{id}/publish", "student C1", 403, r, [
                      ck("status==403", r["status"] == 403, r["status"]),
                      ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ", b.get("fail_code")),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A4 请求体塞身份字段 -> 400 FAIL_SCHEMA
        r = c.call("/api/student/tasks/%s/claim" % task_version_id, TOK_C1, "POST",
                   {"user_id": "ATTACKER", "role": "admin"})
        b = r["body"] or {}
        detail = b.get("detail") or {}
        rec.check("A4", "请求体伪造身份字段 -> 400 FAIL_SCHEMA + detail.also",
                  "POST /api/student/tasks/{tv}/claim (forged body)", "student C1", 400, r, [
                      ck("status==400", r["status"] == 400, r["status"]),
                      ck("fail_code==FAIL_SCHEMA", b.get("fail_code") == "FAIL_SCHEMA", b.get("fail_code")),
                      ck("leaked_identity_fields 含 user_id",
                         "user_id" in (detail.get("leaked_identity_fields") or []),
                         detail.get("leaked_identity_fields")),
                      ck("detail.also==FAIL_AUTHZ", detail.get("also") == "FAIL_AUTHZ", detail.get("also")),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A5 无 token -> 403
        r = c.call("/api/student/tasks", "")
        b = r["body"] or {}
        rec.check("A5", "无 X-Session-Token -> 403 FAIL_AUTHZ",
                  "GET /api/student/tasks (no token)", "(none)", 403, r, [
                      ck("status==403", r["status"] == 403, r["status"]),
                      ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ", b.get("fail_code")),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A6 教师任务列表的响应也不得含明文
        r = c.call("/api/teacher/tasks?class_id=C1-SYN", TOK_TEACHER)
        rec.check("A6", "教师任务列表响应不含明文身份",
                  "GET /api/teacher/tasks?class_id=C1-SYN", "teacher", 200, r, [
                      ck("status==200", r["status"] == 200, r["status"]),
                      ck("无明文学号", not any(p in (r["raw"] or "") for p in PLAIN_IDENTITIES), "raw scan"),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A7 教师跨班查看完成情况 -> 403
        r = c.call("/api/teacher/tasks/%s/completions" % task_id, "demo-student-b")
        rec.check("A7", "学生乙调用教师完成情况接口 -> 403 FAIL_AUTHZ",
                  "GET /api/teacher/tasks/{id}/completions", "student C2", 403, r, [
                      ck("status==403", r["status"] == 403, r["status"]),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A8 event 白名单（C-3 修复的独立复验）：
        #   非法 event 必须 400 且给出 allowed 列表，脏数据不得落库。
        #   注意：此检查必须在第 10 步提交「之前」的语义下才可能 201，
        #   这里任务已提交，因此非法 event 应先撞终态 409（优先级更高）。
        #   为验证白名单本身，我们用一个**新的未提交任务**。
        r = c.call("/api/teacher/tasks", TOK_TEACHER, "POST", {
            "class_id": "C1-SYN", "title": "C-3 白名单验证任务",
            "goal": "验证 event 白名单", "steps": [{"title": "s1"}, {"title": "s2"}]})
        c3_task_id = (r["body"] or {}).get("task_id") or ""
        r = c.call("/api/teacher/tasks/%s/publish" % c3_task_id, TOK_TEACHER, "POST", {})
        c3_tv = (r["body"] or {}).get("task_version_id") or ""
        c.call("/api/student/tasks/%s/claim" % c3_tv, TOK_C1, "POST", {})

        r_bad = c.call("/api/student/tasks/%s/progress" % c3_tv, TOK_C1, "POST",
                       {"step_no": 1, "event": "hacked_done"})
        b_bad = r_bad["body"] or {}
        det = b_bad.get("detail") or {}
        rec.check("A8", "非法 event 被白名单拒绝（C-3 独立复验）",
                  "POST /api/student/tasks/{tv}/progress (event=hacked_done)",
                  "student C1", 400, r_bad, [
                      ck("status==400", r_bad["status"] == 400, r_bad["status"]),
                      ck("fail_code==FAIL_SCHEMA", b_bad.get("fail_code") == "FAIL_SCHEMA", b_bad.get("fail_code")),
                      ck("detail.allowed 列出合法值", bool(det.get("allowed")), det.get("allowed")),
                      ck("allowed 含 step_done", "step_done" in (det.get("allowed") or []), det.get("allowed")),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

        # A9 脏数据未落库 + 合法 event 仍可写
        r_ok = c.call("/api/student/tasks/%s/progress" % c3_tv, TOK_C1, "POST",
                      {"step_no": 1, "event": "step_done"})
        con = sqlite3.connect(core_db)
        try:
            evs = [row[0] for row in con.execute(
                "select event from training_progress_events where task_version_id=?", (c3_tv,))]
        finally:
            con.close()
        rec.check("A9", "非法 event 未落库，合法 event 正常写入（C-3 独立复验）",
                  "POST .../progress + DB 直查", "student C1", 201, r_ok, [
                      ck("合法 event 返回 201", r_ok["status"] == 201, r_ok["status"]),
                      ck("DB 无脏 event", all(e in ("step_done", "step_started",
                                                    "step_failed", "note") for e in evs),
                         evs),
                      ck("DB 含 step_done", "step_done" in evs, evs),
                  ])
        if rec.checks[-1]["status"] != "OK":
            failures += 1

    except Exception:  # noqa: BLE001
        log("\n[FATAL] 未预期异常：\n" + traceback.format_exc())
        failures += 1
    finally:
        snap_after = db_snapshot(core_db, "after")
        try:
            srv.shutdown()
        except Exception:
            pass

    # ---------------- 汇总 ----------------
    ok_steps = sum(1 for s in rec.steps if s["status"] == "OK")
    fail_steps = sum(1 for s in rec.steps if s["status"] == "FAIL")
    ok_checks = sum(1 for s in rec.checks if s["status"] == "OK")
    fail_checks = sum(1 for s in rec.checks if s["status"] == "FAIL")
    twelve = [s for s in rec.steps if isinstance(s["step"], int)]

    log("\n" + "=" * 78)
    log("12 步结果：OK=%d / FAIL=%d（共 %d 步，含 2b）" % (ok_steps, fail_steps, len(rec.steps)))
    log("附加攻击面：OK=%d / FAIL=%d" % (ok_checks, fail_checks))
    log("核心 12 步：OK=%d / FAIL=%d" % (
        sum(1 for s in twelve if s["status"] == "OK"),
        sum(1 for s in twelve if s["status"] == "FAIL")))
    log("\n数据库前后快照：")
    for t in snap_before["counts"]:
        log("  %-28s %6s -> %6s" % (t, snap_before["counts"][t], snap_after["counts"].get(t)))
    log("=" * 78)

    out = {
        "generated_for": "V2-D01-TASK-LIFECYCLE / Agent C 12-step E2E",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base_url": base,
        "isolated_core_db": core_db,
        "note": "隔离临时库；生产 assets/real/library.db 只读未被触碰",
        "summary": {
            "steps_total": len(rec.steps), "steps_ok": ok_steps, "steps_fail": fail_steps,
            "core12_ok": sum(1 for s in twelve if s["status"] == "OK"),
            "core12_fail": sum(1 for s in twelve if s["status"] == "FAIL"),
            "checks_ok": ok_checks, "checks_fail": fail_checks,
            "exit_code": 0 if failures == 0 else 1,
        },
        "key_ids": {"task_id": task_id, "task_version_id": task_version_id,
                    "claim_id": claim_id, "training_run_id": claim_run,
                    "progress_run_id": progress_run},
        "steps": rec.steps,
        "attack_checks": rec.checks,
    }
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    with open(OUT_DB, "w", encoding="utf-8") as fh:
        json.dump({"before": snap_before, "after": snap_after}, fh, ensure_ascii=False, indent=1)
    with open(OUT_LOG, "w", encoding="utf-8") as fh:
        fh.write("\n".join(_LINES) + "\n")

    print("\nsaved: %s" % OUT_JSON)
    print("saved: %s" % OUT_LOG)
    print("saved: %s" % OUT_DB)
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
