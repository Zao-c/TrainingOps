# -*- coding: utf-8 -*-
"""V2-D03-C 隔离夹具：2 个班 + 2 名教师 + 多名学生 + 真实 loopback HTTP。

为什么需要这个模块
------------------
D-01 的验收脚本（scripts/d01_e2e_12steps.py）只需要 1 名教师（C1）。
D-03 的教师工作台必须证明「**统计不跨班聚合**」，那就至少要 2 个班、
2 名教师、多名学生 —— 否则「没串班」是测不出来的（只有一个班时，
任何跨班聚合 bug 都不会显形）。

当前 src/api/app.py 的 DEMO_SESSIONS 只有 demo-teacher-1（仅 C1-SYN）、
demo-student-a（C1）、demo-student-b（C2）。本模块**不修改 src/**，而是：

  1. 用 V2Application(tmp/biz.db, tmp/ckpt.db, tmp/trace.jsonl) 起一个
     完全隔离的应用（独立临时库，绝不碰 assets/real/library.db）；
  2. after-import 覆盖模块级字典 APP.DEMO_SESSIONS —— app.py 的 resolve()
     用的是全局查找 DEMO_SESSIONS.get(token)，因此替换 dict 内容即可让
     「服务端会话表」多出第 2 名教师与更多学生，且**不放宽**任何鉴权路径
     （身份仍然只能来自 X-Session-Token，请求体塞身份字段仍然 400）。

【重要声明 —— 必须写进报告】
  C2 教师（U-SYN-T2）与追加学生（U-SYN-A2 / U-SYN-B2）的身份是
  **测试夹具注入**，不是产品能力：产品里没有「创建教师账号」「C2 教师」
  这条链路，DEMO_SESSIONS 是硬编码演示会话表，不是身份管理系统。
  因此「C2 教师能看 C2 看板」只证明**授权边界实现正确**，
  不证明产品已具备多教师管理能力。

口径
----
* 真实 HTTP：make_server + urllib 打真实 127.0.0.1 端口，绝不直调 dispatch。
* 真实 DB：每轮独立 tempfile 库；对账一律直读 sqlite（不是 ORM 缓存）。
* 不伪造：接口没实现就记 NOT_IMPLEMENTED / NOT PERFORMED，不写「应该通过」。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

EVID = os.path.join(ROOT, "reports", "phase-05", "d03-c-evidence")

# ---------------------------------------------------------------- 身份（token）
#: 现有演示会话（来自 src/api/app.py，未改动）
TOK_TEACHER_C1 = "demo-teacher-1"
TOK_STU_C1_A = "demo-student-a"
TOK_STU_C2_A = "demo-student-b"
#: 夹具注入的会话（仅存在于本脚本进程的 DEMO_SESSIONS 副本里）
TOK_TEACHER_C2 = "demo-teacher-2"
TOK_STU_C1_B = "demo-student-a2"
TOK_STU_C2_B = "demo-student-b2"

U_TEACHER_C2 = "U-SYN-T2"
U_STU_C1_B = "U-SYN-A2"
U_STU_C2_B = "U-SYN-B2"

#: 明文学号黑名单（响应体里绝不允许出现）
PLAIN_IDENTITIES = (
    "U-SYN-A", "U-SYN-B", "U-SYN-T1", "U-SYN-T2",
    "U-SYN-A2", "U-SYN-B2", "U-SYN-ADMIN",
)

#: 班级（唯一权威表见 src/contracts/class_ids.py）
C1 = "C1-SYN"
C2 = "C2-SYN"

#: 审计动作名（冻结字符串；Agent B 的批量核验必须用这个名字）
AUDIT_TEACHER_REVIEW_TASK = "TEACHER_REVIEW_TASK"


# ------------------------------------------------------------------ HTTP 客户端
class Client:
    """真实 loopback HTTP 客户端（urllib，零第三方依赖）。"""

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
                        "raw": raw}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {"_raw": raw[:400]}
            return {"status": exc.code, "body": payload,
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "raw": raw}
        except Exception as exc:  # noqa: BLE001
            return {"status": None,
                    "body": {"_error": type(exc).__name__ + ": " + str(exc)},
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "raw": ""}


# ------------------------------------------------------------------ 数据库直读
#: D-03 相关的全部表（存在性由 assert 断言，缺表即视为功能未交付）
CORE_TABLES = (
    "published_tasks", "task_claims", "training_progress_events",
    "training_runs", "audit_records", "enrollments", "difficulty_records",
)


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
        for t in CORE_TABLES + ("task_review_records",):
            try:
                out["counts"][t] = con.execute(
                    "select count(*) from " + t).fetchone()[0]
            except sqlite3.Error:
                out["counts"][t] = "MISSING"
    finally:
        con.close()
    return out


# --------------------------------------------------------------- 指标独立计算
def expand_class(path: str, class_id: str):
    """班级 -> 全部历史写法（读侧兼容；与 src/contracts/class_ids.expand 同源）。"""
    from src.contracts.class_ids import expand
    return expand(class_id)


def metric_enrolled_students(path: str, class_id: str):
    """M2 应参与学生数：COUNT(enrollments WHERE class_id IN expand AND role='student')。"""
    ids = expand_class(path, class_id)
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    v = q1(path,
           "select count(distinct user_id) from enrollments "
           "where role='student' and class_id in (%s)" % marks, tuple(ids))
    return v


def metric_task_claims(path: str, task_version_id: str):
    """M3/M5/M6：某任务的 领取 / 进行中 / 已提交（按 claim 去重）。"""
    return {
        "claimed": q1(path,
                      "select count(distinct claim_id) from task_claims "
                      "where task_version_id=?", (task_version_id,)),
        "in_progress": q1(path,
                          "select count(distinct claim_id) from task_claims "
                          "where task_version_id=? and status='claimed'",
                          (task_version_id,)),
        "submitted": q1(path,
                        "select count(distinct claim_id) from task_claims "
                        "where task_version_id=? and status='submitted'",
                        (task_version_id,)),
    }


def metric_reviews(path: str, task_version_id: str, verdict: str = None):
    """M7：某任务 claims 上的核验行数（表不存在 -> None，表示来源不可用）。"""
    if not table_exists(path, "task_review_records"):
        return None
    sql = ("select count(*) from task_review_records r where r.claim_id in "
           "(select claim_id from task_claims where task_version_id=?)")
    params = [task_version_id]
    if verdict:
        sql += " and r.verdict=?"
        params.append(verdict)
    return q1(path, sql, tuple(params))


def metric_pending(path: str, task_version_id: str = None):
    """M10：已提交且尚无任何核验行。"""
    has_tbl = table_exists(path, "task_review_records")
    if has_tbl:
        sql = ("select count(*) from task_claims c where c.status='submitted' "
               "and c.claim_id not in (select claim_id from task_review_records)")
    else:
        sql = "select count(*) from task_claims c where c.status='submitted'"
    params = ()
    if task_version_id:
        sql += " and c.task_version_id=?"
        params = (task_version_id,)
    return q1(path, sql, params)


def claim_rows(path: str, task_version_id: str = None, status: str = None):
    sql = ("select claim_id, user_id, class_id, task_version_id, training_run_id,"
           " status, submitted_at from task_claims")
    where, params = [], []
    if task_version_id:
        where.append("task_version_id=?")
        params.append(task_version_id)
    if status:
        where.append("status=?")
        params.append(status)
    if where:
        sql += " where " + " and ".join(where)
    return qall(path, sql + " order by id", tuple(params))


def review_rows(path: str, task_version_id: str = None):
    if not table_exists(path, "task_review_records"):
        return []
    sql = "select * from task_review_records"
    params = ()
    if task_version_id:
        sql += (" where claim_id in (select claim_id from task_claims "
                "where task_version_id=?)")
        params = (task_version_id,)
    return qall(path, sql + " order by id", params)


def audit_count(path: str, action: str):
    return q1(path, "select count(*) from audit_records where action=?",
              (action,))


# ------------------------------------------------------------------ 结果记录器
def ck(name, ok, detail=""):
    return {"name": name, "pass": bool(ok), "detail": detail}


#: 单步状态：OK / FAIL / NOT_IMPLEMENTED / NOT_PERFORMED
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
        self.items = []   # 全部记录（step / check）
        self._lines = []

    def log(self, msg=""):
        # 控制台可能是 GBK；任何不可编码字符都要降级而不是崩掉整轮验收。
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
            self.log("  >>> 该接口在本轮**尚未接线**（app.dispatch 兜底 404）：记 NOT IMPLEMENTED，不算通过。")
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
                          and s["steps_not_performed"] == 0
                          and s["checks_not_implemented"] == 0)
        s["exit_code"] = 0 if s["all_green"] else 1
        return s


# --------------------------------------------------------------------- 隔离应用
class Lab:
    """一个实例 = 一个隔离应用 + 一个真实 HTTP 服务器 + 夹具数据。

    生命周期：start() -> (测试) -> stop()。临时目录由 tempfile 创建，
    退出时不删除（证据里保留路径，便于人工复核）。
    """

    def __init__(self, prefix="d03_c_"):
        self.tmp = tempfile.mkdtemp(prefix=prefix)
        self.core_db = os.path.join(self.tmp, "biz.db")
        self.ckpt_db = os.path.join(self.tmp, "ckpt.db")
        self.trace = os.path.join(self.tmp, "trace.jsonl")
        self.app = None
        self.server = None
        self.base = ""
        self.fixture_report = {}

    # ------------------------------------------------------------------
    def start(self):
        from src.api.app import V2Application, make_server
        import src.api.app as APP

        # 1) 隔离应用（独立临时库）
        self.app = V2Application(self.core_db, self.ckpt_db, self.trace)
        # 2) 夹具：注入第 2 名教师 + 追加学生。
        #    resolve() 用模块级全局 DEMO_SESSIONS，因此 update 即生效。
        APP.DEMO_SESSIONS[TOK_TEACHER_C2] = {
            "user_id": U_TEACHER_C2, "role": "teacher",
            "class_scope_ids": [C2], "training_run_id": "",
            "task_version_id": "", "label": "教师二（C2-SYN）【测试夹具注入】",
        }
        APP.DEMO_SESSIONS[TOK_STU_C1_B] = {
            "user_id": U_STU_C1_B, "role": "student",
            "class_scope_ids": [C1], "training_run_id": "",
            "task_version_id": "", "label": "学生丙（C1-SYN）【测试夹具注入】",
        }
        APP.DEMO_SESSIONS[TOK_STU_C2_B] = {
            "user_id": U_STU_C2_B, "role": "student",
            "class_scope_ids": [C2], "training_run_id": "",
            "task_version_id": "", "label": "学生丁（C2-SYN）【测试夹具注入】",
        }
        self.fixture_report["sessions_injected"] = [
            TOK_TEACHER_C2, TOK_STU_C1_B, TOK_STU_C2_B]
        self.fixture_report["note"] = (
            "C2 教师与学生丙/丁的身份是 **测试夹具注入**（覆盖模块级 "
            "DEMO_SESSIONS dict），不是产品能力：产品没有多教师管理链路。")

        # 3) 夹具：补 enrollments（C2 教师、C1 第二名学生、C2 第二名学生）
        self._seed_enrollments()

        # 4) 真实 HTTP 服务器（loopback，随机端口）
        self.server = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        return self

    def _seed_enrollments(self):
        from sqlalchemy import select
        from src.persistence.models import EnrollmentRow
        from src.persistence.seed import SYN

        rows = [
            (U_TEACHER_C2, C2, "teacher"),
            (U_STU_C1_B, C1, "student"),
            (U_STU_C2_B, C2, "student"),
        ]
        added = []
        with self.app.Session() as s:
            for uid, cid, role in rows:
                hit = s.execute(select(EnrollmentRow).where(
                    EnrollmentRow.user_id == uid,
                    EnrollmentRow.class_id == cid)).scalars().first()
                if hit is None:
                    s.add(EnrollmentRow(user_id=uid, class_id=cid, role=role,
                                       tenant_id=SYN["tenant"]))
                    added.append({"user_id": uid, "class_id": cid, "role": role})
            s.commit()
        self.fixture_report["enrollments_added"] = added
        self.fixture_report["enrollments_existed"] = [
            {"user_id": SYN["student_a"], "class_id": SYN["class_1"], "role": "student"},
            {"user_id": SYN["student_b"], "class_id": SYN["class_2"], "role": "student"},
            {"user_id": SYN["teacher"], "class_id": SYN["class_1"], "role": "teacher"},
        ]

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


# ------------------------------------------------------------- 业务操作捷径
def create_and_publish(client, token, class_id, title, steps, deadline="",
                       course_code="ROB-OFL"):
    """教师创建草稿 + 发布；返回 (task_id, task_version_id, create_resp, pub_resp)。

    这是**真实 HTTP**：走 POST /api/teacher/tasks 与 .../publish。
    """
    body = {"class_id": class_id, "course_code": course_code, "title": title,
            "goal": title + "（D-03-C 验收用）",
            "steps": [{"title": s, "detail": s} for s in steps],
            "requirements": "D-03-C 独立验收构造", "deadline": deadline}
    r_create = client.call("/api/teacher/tasks", token, "POST", body)
    task_id = (r_create["body"] or {}).get("task_id") or ""
    r_pub = client.call("/api/teacher/tasks/%s/publish" % task_id, token,
                        "POST", {}) if task_id else {"status": None, "body": {}}
    tv = (r_pub["body"] or {}).get("task_version_id") or ""
    return task_id, tv, r_create, r_pub


def student_flow(client, token, task_version_id, steps_to_do, submit=True):
    """学生真实流程：领取 -> 记录 N 步进度 -> 提交。返回关键响应。"""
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
                         "note": "D-03-C 第 %d 步" % n})
        out["progress"].append(r)
    out["submit"] = None
    if submit:
        out["submit"] = client.call(
            "/api/student/tasks/%s/submit" % task_version_id, token, "POST", {})
    return out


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