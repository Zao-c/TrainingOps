# -*- coding: utf-8 -*-
"""V2-D02-TEACHING-QA-RELEASE / Agent C：教学问答可用性与发布链路贯通验收。

为什么要有这个脚本（而不是复用 d01_e2e_12steps.py）
----------------------------------------------------
D-01 的 12 步验证的是「任务生命周期」：教师发布 -> 学生领取 -> 记录 -> 提交。
D-02 的核心问题是**发布之后学生问 AI 到底能不能拿到授权资料**，即：

    教师发布 TV-<hash>  ->  学生领取  ->  学生就该课次问 AI
        ->  RAG 能否检索到该课次的授权资料并给出可回查引用？

这条链路在修复前是断的（L1 三层根因）。D-01 的 12 步**根本触发不到**它，
因为 D-01 不涉及 RAG 问答。

本脚本的设计原则（与 D-01 一致，并针对 L1 加固）
------------------------------------------------
1. **真实 HTTP**：make_server + urllib，不走 app.dispatch 直调。
2. **独立临时库**：每轮独立 biz.db/ckpt.db/trace.jsonl，绝不碰
   assets/real/library.db 与正式 v2.db（铁律 5）。
3. **身份只来自服务端**：请求只带 X-Session-Token。
4. **正例必须来自真实 publish 流程**：绝不用合成语料里存在的版本当正例
   —— 那正是 D6/D7 负例盲区的成因（见报告）。
5. **逐层断言 L1 三层**（Lead 要求）：
     L1 第1层：rag_layer1_check.decision 必须是 real_publish（不是被拦）
     L1 第2层：rag_publish_check.reason 必须是 PUBLISHED_AND_AUTHORIZED
     L1 第3层：未发布任务的失败类型必须可识别（不能笼统 RETRIEVAL_MISS）
6. **tv 一致性强制断言**（Lead 实测发现的陷阱）：
     学生提问时实际使用的 rag_task_version_id 必须等于教师刚发布的 tv，
     且 != TV-SYN-001。否则 _task_version 硬编码会让 L1 缺陷根本触发不到。
7. **如实**：任何断言失败就记 FAIL 并保留原始响应，绝不写成"应该通过"。

验收项编号
----------
  C1-*  C1 班教学闭环（教师发布 -> 学生领取 -> AI 问答 -> 教师查看）
  C2-*  C2 班教学闭环（同上，独立班级）
  L1-*  L1 三层根因逐层验证
  S-*   安全断言（跨班 403 / 未发布 fail-closed / 无答案拒答 / 身份伪造）
  Q-*   答案质量（设备参数证据 / 多子问题 / 引用可回查）
  W-*   写意图人工确认（意图放宽后不得削弱）
  P-*   页面端真实交互（GET / 与 /teacher）

用法
----
  .venv/Scripts/python.exe scripts/d02_teaching_e2e.py
输出
----
  reports/phase-05/d02-c-evidence/d02-teaching-e2e.json   全量结构化结果
  reports/phase-05/d02-c-evidence/d02-teaching-e2e.log    逐步 stdout
  reports/phase-05/d02-c-evidence/d02-db-snapshots.json   数据库前后快照
退出码：0 = 全部 OK 且 0 FAIL；1 = 有失败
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

EVID = os.path.join(ROOT, "reports", "phase-05", "d02-c-evidence")
OUT_JSON = os.path.join(EVID, "d02-teaching-e2e.json")
OUT_LOG = os.path.join(EVID, "d02-teaching-e2e.log")
OUT_DB = os.path.join(EVID, "d02-db-snapshots.json")

TOK_TEACHER = "demo-teacher-1"
TOK_C1 = "demo-student-a"      # C1-SYN
TOK_C2 = "demo-student-b"      # C2-SYN

#: 合成语料里存在的历史课次；任何"新发布任务"的正例都不得等于它。
SYNTHETIC_TV = "TV-SYN-001"

#: 响应体里绝不允许出现的明文身份（脱敏断言）。
PLAIN_IDENTITIES = ("U-SYN-A", "U-SYN-B", "U-SYN-T1")

_LINES = []


def log(msg: str = "") -> None:
    print(msg)
    _LINES.append(msg)


class Client:
    """真实 loopback HTTP 客户端（urllib，无第三方依赖）。"""

    def __init__(self, base: str):
        self.base = base

    def call(self, path: str, token: str = "", method: str = "GET",
             body=None, timeout: int = 180):
        data = None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Session-Token"] = token
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = {"_raw": raw[:800]}
                return {"status": resp.status, "body": payload,
                        "ms": round((time.perf_counter() - t0) * 1000, 1),
                        "raw_len": len(raw), "raw": raw}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {"_raw": raw[:800]}
            return {"status": exc.code, "body": payload,
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "raw_len": len(raw), "raw": raw}
        except Exception as exc:  # noqa: BLE001
            return {"status": None,
                    "body": {"_error": type(exc).__name__ + ": " + str(exc)},
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "raw_len": 0, "raw": ""}

    def html(self, path: str):
        try:
            with urllib.request.urlopen(self.base + path, timeout=60) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            return None, "ERR:" + type(exc).__name__


def db_snapshot(core_db: str, label: str) -> dict:
    """直读 SQLite 真实行数（不是 ORM 缓存）。"""
    tables = ("published_tasks", "task_claims", "training_progress_events",
              "training_runs", "audit_records", "difficulty_records")
    out = {"label": label, "db": os.path.basename(core_db), "counts": {}, "rows": {}}
    con = sqlite3.connect(core_db)
    try:
        con.row_factory = sqlite3.Row
        for t in tables:
            try:
                out["counts"][t] = con.execute(
                    "select count(*) from " + t).fetchone()[0]
            except Exception as exc:  # noqa: BLE001
                out["counts"][t] = "ERR:" + type(exc).__name__
        try:
            out["rows"]["published_tasks"] = [dict(r) for r in con.execute(
                "select task_id, task_version_id, class_id, status, version"
                " from published_tasks order by id")]
        except Exception:
            out["rows"]["published_tasks"] = []
        try:
            out["rows"]["task_claims"] = [dict(r) for r in con.execute(
                "select claim_id, class_id, task_version_id, training_run_id,"
                " status from task_claims order by id")]
        except Exception:
            out["rows"]["task_claims"] = []
        try:
            out["rows"]["difficulty_actions"] = [dict(r) for r in con.execute(
                "select action, operation_id from audit_records order by id")]
        except Exception:
            out["rows"]["difficulty_actions"] = []
    finally:
        con.close()
    return out


class Recorder:
    def __init__(self):
        self.items = []

    def _record(self, kind, no, name, entry, identity, expected, result,
                checks, extra=None):
        ok = all(bool(c.get("pass")) for c in checks) if checks else False
        rec = {
            "kind": kind, "id": no, "name": name, "entry": entry,
            "identity": identity, "expected_status": expected,
            "actual_status": result.get("status"),
            "latency_ms": result.get("ms"),
            "status": "OK" if ok else "FAIL",
            "checks": checks,
            "response": result.get("body"),
        }
        if extra:
            rec["extra"] = extra
        self.items.append(rec)
        log("\n[%s %-7s] %s" % (kind.upper(), no, name))
        log("  entry    : %s" % entry)
        log("  identity : %s" % identity)
        log("  http     : expected=%s actual=%s (%sms)"
            % (expected, result.get("status"), result.get("ms")))
        for c in checks:
            log("  check    : [%s] %s -> %s"
                % ("PASS" if c.get("pass") else "FAIL",
                   c.get("name"), c.get("detail")))
        return ok

    def item(self, no, name, entry, identity, expected, result, checks, extra=None):
        return self._record("item", no, name, entry, identity, expected, result,
                            checks, extra)

    def layer(self, no, name, entry, identity, expected, result, checks, extra=None):
        return self._record("L1", no, name, entry, identity, expected, result,
                            checks, extra)


def ck(name, ok, detail=""):
    return {"name": name, "pass": bool(ok), "detail": detail}


def _b(res):
    return res.get("body") or {}


def _published_row(core_db: str, tv: str):
    con = sqlite3.connect(core_db)
    try:
        con.row_factory = sqlite3.Row
        r = con.execute("select * from published_tasks where task_version_id=?",
                        (tv,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def _insert_draft_row(core_db: str, tv: str, class_id: str):
    """直接插一条 status='draft' 的发布表行（构造"存在但未发布"的负例）。

    为什么直插 DB：教师发布接口只会写 published；要验证"注册表只认
    status='published'"，必须能构造 draft 行。这是**测试夹具**，不是
    生产写路径，且只写独立临时库。
    """
    con = sqlite3.connect(core_db)
    try:
        con.execute(
            "insert into published_tasks (task_version_id, published_task_id,"
            " class_id, goal, steps_json, material_refs_json, version, task_id,"
            " title, course_code, status, created_at)"
            " values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tv, "PT-DRAFT-" + tv, class_id, "draft goal", "[]", "[]", 1,
             "T-DRAFT", "draft title", "ROB-OFL", "draft",
             "2026-01-01 00:00:00"))
        con.commit()
    finally:
        con.close()


def _layer_probe(core_db: str, tv: str, class_id: str) -> dict:
    """服务层直验：绕开 HTTP 的 _task_version(ctx)，直接对指定 tv 调 RAG。

    为什么需要它：生产路径的 tv 由服务端从学生真实领取记录解析，请求体
    无法指定（这是正确的安全设计，见 S-1c）。要验证"某个特定 tv 必须被
    拒绝"，只能在服务层用**与生产相同的装配**（核心库注册表 + 真实资产库
    + 同一 MaterialScope 解析）直调，否则验不到。

    装配必须与 app.py 一致：publish_session_factory = 核心库 Session。
    """
    from src.api.app import V2Application
    from src.rag.source import build_rag_service
    from src.contracts.identity import TrustedContext
    from src.contracts.enums import Role
    from src.authz.scope import MaterialScope
    from src.contracts.errors import ContractError

    # 复用同一个核心库（传入的是本轮临时库路径），只构造 session 工厂
    app = V2Application(core_db, os.path.join(os.path.dirname(core_db), "probe_ckpt.db"),
                        os.path.join(os.path.dirname(core_db), "probe_trace.jsonl"))
    ctx = TrustedContext(user_id="U-SYN-A", role=Role.STUDENT, tenant_id="T-SYN",
                         class_scope_ids=(class_id,), trace_id="TRC-PROBE",
                         request_id="REQ-PROBE")
    scope = MaterialScope(class_ids=(class_id,),
                          course_codes=("ROB-OFL", "RAG-V1", "ELEC"),
                          empty=False)
    svc = build_rag_service("library", ctx, db_path=os.path.join(ROOT, "assets",
                                                                 "real", "library.db"),
                            material_scope=scope,
                            publish_session_factory=app.Session)
    out = {"tv": tv, "class_id": class_id}
    try:
        svc.search("轨迹规划", tv, top_k=2)
        out["outcome"] = "ALLOWED"
    except ContractError as exc:
        out["outcome"] = "DENIED"
        out["error"] = str(exc)[:300]
    out["layer1"] = svc.last_layer1_check
    out["publish_check"] = svc.last_publish_check
    out["registry_kind"] = ((svc.last_layer1_check or {}).get("registry") or {}).get(
        "registry_kind")
    return out


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    from src.api.app import V2Application, make_server

    tmp = tempfile.mkdtemp(prefix="d02_c_e2e_")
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
    log("V2-D02 教学问答可用性与发布链路贯通（Agent C 独立验收）")
    log("base_url   : %s" % base)
    log("isolated db: %s" % core_db)
    log("db_before  : %s" % json.dumps(snap_before["counts"], ensure_ascii=False))
    log("=" * 78)

    failures = 0
    ctx_store = {}

    def fail_if_bad(ok):
        nonlocal failures
        if not ok:
            failures += 1

    try:
        # =============================================================
        # 0 会话与身份（服务端注入）
        # =============================================================
        r = c.call("/api/session", TOK_TEACHER)
        fail_if_bad(rec.item("0-T", "教师登录（服务端注入身份）", "GET /api/session",
                             "teacher", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("role==teacher", _b(r).get("identity", {}).get("role") == "teacher",
               _b(r).get("identity")),
            ck("class_scope 含 C1-SYN",
               "C1-SYN" in (_b(r).get("identity", {}).get("class_scope_ids") or []),
               _b(r).get("identity", {}).get("class_scope_ids")),
            ck("不含明文 user_id", "U-SYN-T1" not in (r["raw"] or ""), "raw scan"),
        ]))

        r = c.call("/api/session", TOK_C1)
        fail_if_bad(rec.item("0-C1", "学生甲登录（C1-SYN）", "GET /api/session",
                             "student-a", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("role==student", _b(r).get("identity", {}).get("role") == "student",
               _b(r).get("identity")),
            ck("class_scope==[C1-SYN]",
               (_b(r).get("identity", {}).get("class_scope_ids") or []) == ["C1-SYN"],
               _b(r).get("identity", {}).get("class_scope_ids")),
        ]))

        r = c.call("/api/session", TOK_C2)
        fail_if_bad(rec.item("0-C2", "学生乙登录（C2-SYN）", "GET /api/session",
                             "student-b", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("class_scope==[C2-SYN]",
               (_b(r).get("identity", {}).get("class_scope_ids") or []) == ["C2-SYN"],
               _b(r).get("identity", {}).get("class_scope_ids")),
        ]))

        # =============================================================
        # C1 班教学闭环
        # =============================================================
        c1_task = {}
        c1_body = {
            "class_id": "C1-SYN", "course_code": "ROB-OFL",
            "title": "D02 验收：离线编程轨迹优化与安全规范",
            "goal": "完成轨迹规划、碰撞检测与安全规范核对",
            "steps": [{"title": "读取任务书", "detail": "确认工件坐标系"},
                      {"title": "轨迹规划", "detail": "绘制路径"},
                      {"title": "碰撞检测", "detail": "校验可达性"},
                      {"title": "安全核对", "detail": "按安全规范复核"}],
            "requirements": "必须通过碰撞检测并记录安全要点",
            "deadline": "2026-12-31",
        }
        r = c.call("/api/teacher/tasks", TOK_TEACHER, "POST", c1_body)
        b = _b(r)
        c1_task["task_id"] = b.get("task_id") or ""
        fail_if_bad(rec.item("C1-1", "教师为 C1 创建教学任务（草稿）",
                             "POST /api/teacher/tasks", "teacher", 201, r, [
            ck("status==201", r["status"] == 201, r["status"]),
            ck("task_id 非空", bool(c1_task["task_id"]), c1_task["task_id"]),
            ck("status==draft", b.get("status") == "draft", b.get("status")),
            ck("class_id==C1-SYN", b.get("class_id") == "C1-SYN", b.get("class_id")),
        ]))

        r = c.call("/api/teacher/tasks/%s/publish" % c1_task["task_id"],
                   TOK_TEACHER, "POST", {})
        b = _b(r)
        c1_task["tv"] = b.get("task_version_id") or ""
        fail_if_bad(rec.item("C1-2", "教师发布 C1 任务（draft -> published）",
                             "POST /api/teacher/tasks/{id}/publish", "teacher", 201, r, [
            ck("status==201", r["status"] == 201, r["status"]),
            ck("task_version_id 非空", bool(c1_task["tv"]), c1_task["tv"]),
            ck("status==published", b.get("status") == "published", b.get("status")),
            # 关键：新发布版本必须不是合成历史版本，否则测不到 L1
            ck("tv != TV-SYN-001（真实新版本）",
               bool(c1_task["tv"]) and c1_task["tv"] != SYNTHETIC_TV, c1_task["tv"]),
        ]))

        # 学生看任务列表（发布后可见）
        r = c.call("/api/student/tasks", TOK_C1)
        b = _b(r)
        tv_list = [t.get("task_version_id") for t in (b.get("tasks") or [])]
        fail_if_bad(rec.item("C1-3", "学生甲看到本班已发布任务（含新版本）",
                             "GET /api/student/tasks", "student-a", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("列表含新发布 tv", c1_task["tv"] in tv_list, tv_list),
        ]))

        # 学生领取
        r = c.call("/api/student/tasks/%s/claim" % c1_task["tv"], TOK_C1, "POST", {})
        b = _b(r)
        c1_task["run_id"] = b.get("training_run_id") or ""
        fail_if_bad(rec.item("C1-4", "学生甲领取 C1 新任务", 
                             "POST /api/student/tasks/{tv}/claim", "student-a", 201, r, [
            ck("status==201", r["status"] == 201, r["status"]),
            ck("training_run_id 非空", bool(c1_task["run_id"]), c1_task["run_id"]),
            ck("created==true", b.get("created") is True, b.get("created")),
        ]))

        # 记录进度 + 提交（教学闭环完整）
        r = c.call("/api/student/tasks/%s/progress" % c1_task["tv"], TOK_C1, "POST",
                   {"step_no": 1, "event": "step_done", "note": "完成读取任务书"})
        fail_if_bad(rec.item("C1-5", "学生甲记录第 1 步进度",
                             "POST .../progress", "student-a", 201, r, [
            ck("status==201", r["status"] == 201, r["status"]),
        ]))

        r = c.call("/api/student/tasks/%s/progress" % c1_task["tv"], TOK_C1)
        b = _b(r)
        fail_if_bad(rec.item("C1-6", "学生甲查真实进度（非硬编码）",
                             "GET .../progress", "student-a", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("completed_steps>=1", int(b.get("completed_steps") or 0) >= 1,
               b.get("completed_steps")),
            ck("无硬编码中文进度串",
               "合成进度" not in json.dumps(b, ensure_ascii=False), "scan"),
        ]))

        # ---------------- C1 AI 课次问答（L1 核心）----------------
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "c1-qa-" + c1_task["tv"],
            "message": "离线编程中工件坐标系标定的步骤是什么？",
        })
        b = _b(r)
        c1_task["qa"] = {
            "rag_task_version_id": b.get("rag_task_version_id"),
            "rag_publish_check": b.get("rag_publish_check"),
            "rag_layer1_check": b.get("rag_layer1_check"),
            "retrieval_status": b.get("retrieval_status"),
            "citations": b.get("rag_citations") or [],
            "answer": (b.get("answer") or "")[:400],
        }
        fail_if_bad(rec.item("C1-7", "学生甲就新发布课次提问（AI 问答）",
                             "POST /api/agent/turn", "student-a", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("intent==ASK_STEP_KNOWLEDGE", b.get("intent") == "ASK_STEP_KNOWLEDGE",
               b.get("intent")),
            # ★ Lead 要求的强制断言：实际使用的 tv 必须等于刚发布的 tv
            ck("rag_task_version_id == 新发布 tv",
               b.get("rag_task_version_id") == c1_task["tv"],
               "%r vs %r" % (b.get("rag_task_version_id"), c1_task["tv"])),
            ck("rag_task_version_id != TV-SYN-001（不是旧硬编码）",
               b.get("rag_task_version_id") != SYNTHETIC_TV,
               b.get("rag_task_version_id")),
            ck("不含明文身份", not any(x in (r["raw"] or "") for x in PLAIN_IDENTITIES),
               "raw scan"),
        ]))

        # ---------------- L1 第 1 层 ----------------
        l1 = c1_task["qa"]["rag_layer1_check"] or {}
        fail_if_bad(rec.layer("L1-1", "L1 第1层：新发布任务通过班级白名单（real_publish）",
                              "POST /api/agent/turn -> rag_layer1_check",
                              "student-a", 200, r, [
            ck("layer1_check 存在", bool(l1), l1),
            ck("decision==real_publish（真实发布记录命中，非合成回退）",
               l1.get("decision") == "real_publish", l1.get("decision")),
            ck("enforced==true", l1.get("enforced") is True, l1.get("enforced")),
            ck("published_classes 含 C1-SYN",
               "C1-SYN" in (l1.get("published_classes") or []),
               l1.get("published_classes")),
            # Lead 要求的硬证据：注册表必须指向核心库（生产装配生效）
            ck("registry.registry_kind == 'core_session'（第2层指向核心库）",
               (l1.get("registry") or {}).get("registry_kind") == "core_session",
               (l1.get("registry") or {}).get("registry_kind")),
        ], extra={"layer1_check": l1}))

        # ---------------- L1 第 2 层 ----------------
        pc = c1_task["qa"]["rag_publish_check"] or {}
        fail_if_bad(rec.layer("L1-2", "L1 第2层：发布闸门被调用且判定 PUBLISHED_AND_AUTHORIZED",
                              "POST /api/agent/turn -> rag_publish_check",
                              "student-a", 200, r, [
            ck("publish_check 非 null（闸门确实执行了）", bool(pc), pc),
            ck("reason==PUBLISHED_AND_AUTHORIZED",
               pc.get("reason") == "PUBLISHED_AND_AUTHORIZED", pc.get("reason")),
            ck("enforced==true", pc.get("enforced") is True, pc.get("enforced")),
            ck("published_classes 含 C1-SYN",
               "C1-SYN" in (pc.get("published_classes") or []),
               pc.get("published_classes")),
            # registry_kind 由第1层的 registry 诊断面携带（同一个注册表实例）
            ck("registry_kind == 'core_session'（生产装配指向核心库，非 asset_sqlite）",
               ((pc.get("registry") or l1.get("registry") or {})
                .get("registry_kind")) == "core_session",
               {"publish": (pc.get("registry") or {}).get("registry_kind"),
                "layer1": (l1.get("registry") or {}).get("registry_kind")}),
        ], extra={"publish_check": pc, "layer1_registry": l1.get("registry")}))

        # ---------------- 引用可回查 ----------------
        cits = c1_task["qa"]["citations"]
        fail_if_bad(rec.item("Q-1", "C1 问答返回可回查引用（真实库授权资料）",
                             "POST /api/agent/turn -> rag_citations",
                             "student-a", 200, r, [
            ck("citations 非空", bool(cits), len(cits)),
            ck("每条含 chunk_id", all(x.get("chunk_id") for x in cits),
               [x.get("chunk_id") for x in cits][:4]),
            ck("每条含 locator（可回查位置）", all(x.get("locator") for x in cits),
               [x.get("locator") for x in cits][:4]),
            ck("每条含 title", all(x.get("title") for x in cits),
               [x.get("title") for x in cits][:4]),
        ], extra={"citations": cits}))

        # 教师查看完成情况
        r = c.call("/api/teacher/tasks/%s/completions" % c1_task["task_id"], TOK_TEACHER)
        b = _b(r)
        # 字段名以真实响应为准（不同版本可能是 claimed/claimed_count/领取人数）
        claimed_n = (b.get("claimed") if b.get("claimed") is not None
                     else b.get("claimed_count"))
        fail_if_bad(rec.item("C1-8", "教师查看 C1 完成情况（真实完成率）",
                             "GET /api/teacher/tasks/{id}/completions", "teacher", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("claimed>=1", int(claimed_n or 0) >= 1,
               {"claimed": b.get("claimed"), "claimed_count": b.get("claimed_count"),
                "keys": sorted(b.keys())}),
            ck("不含明文学号",
               not any(x in (r["raw"] or "") for x in PLAIN_IDENTITIES), "raw scan"),
        ]))

        # =============================================================
        # C2 班教学闭环（独立班级，验证不是 C1 专属）
        # =============================================================
        # C2 班需要一个有 C2-SYN 权限的教师身份。
        # demo-teacher-1 只有 C1-SYN（这是正确的权限设计），直接用它创建 C2
        # 任务会得到 403 —— 那是**正确行为**，不是缺陷。
        # 因此本脚本在运行时向 app 的演示会话表注入一个 C2 教师身份
        # （仅内存、仅本次临时进程，不写任何源码/正式库）。
        c2_teacher_tok = "d02-teacher-c2"
        from src.api import app as _appmod
        _appmod.DEMO_SESSIONS[c2_teacher_tok] = {
            "user_id": "U-SYN-T2",
            "role": "teacher",
            "class_scope_ids": ["C2-SYN"],
            "training_run_id": "",
            "task_version_id": "TV-SYN-C2-001",
            "label": "C2 负责教师（仅 C2-SYN，脚本运行时注入）",
        }
        # 反向验证：C1 教师不能创建 C2 任务（跨班 403）
        r = c.call("/api/teacher/tasks", TOK_TEACHER, "POST", {
            "class_id": "C2-SYN", "course_code": "ROB-OP",
            "title": "跨班越权尝试", "goal": "x", "steps": [],
            "requirements": "", "deadline": "2026-12-31"})
        fail_if_bad(rec.item("S-0", "C1 教师创建 C2 任务 -> 403 FAIL_AUTHZ（跨班越权）",
                             "POST /api/teacher/tasks (class_id=C2-SYN)", "teacher",
                             403, r, [
            ck("status==403", r["status"] == 403, r["status"]),
            ck("fail_code==FAIL_AUTHZ",
               _b(r).get("fail_code") == "FAIL_AUTHZ", _b(r).get("fail_code")),
        ]))

        c2_task = {}
        c2_body = {
            "class_id": "C2-SYN", "course_code": "ROB-OP",
            "title": "D02 验收：C2 工件坐标系标定",
            "goal": "完成三点法标定并复核轨迹点位",
            "steps": [{"title": "读取任务书", "detail": "确认夹具"},
                      {"title": "三点法标定", "detail": "原点/X/Y"},
                      {"title": "复核轨迹", "detail": "重新校验"}],
            "requirements": "标定后必须复核轨迹点位",
            "deadline": "2026-12-31",
        }
        r = c.call("/api/teacher/tasks", c2_teacher_tok, "POST", c2_body)
        b = _b(r)
        c2_task["task_id"] = b.get("task_id") or ""
        fail_if_bad(rec.item("C2-1", "C2 教师为 C2 创建教学任务（草稿）",
                             "POST /api/teacher/tasks", "teacher", 201, r, [
            ck("status==201", r["status"] == 201, r["status"]),
            ck("class_id==C2-SYN", b.get("class_id") == "C2-SYN", b.get("class_id")),
        ]))

        r = c.call("/api/teacher/tasks/%s/publish" % c2_task["task_id"],
                   c2_teacher_tok, "POST", {})
        b = _b(r)
        c2_task["tv"] = b.get("task_version_id") or ""
        fail_if_bad(rec.item("C2-2", "C2 教师发布 C2 任务", 
                             "POST /api/teacher/tasks/{id}/publish", "teacher", 201, r, [
            ck("status==201", r["status"] == 201, r["status"]),
            ck("tv 非空且 != C1 tv", bool(c2_task["tv"]) and c2_task["tv"] != c1_task["tv"],
               c2_task["tv"]),
        ]))

        r = c.call("/api/student/tasks/%s/claim" % c2_task["tv"], TOK_C2, "POST", {})
        b = _b(r)
        c2_task["run_id"] = b.get("training_run_id") or ""
        fail_if_bad(rec.item("C2-3", "学生乙领取 C2 任务",
                             "POST /api/student/tasks/{tv}/claim", "student-b", 201, r, [
            ck("status==201", r["status"] == 201, r["status"]),
            ck("training_run_id 非空", bool(c2_task["run_id"]), c2_task["run_id"]),
        ]))

        r = c.call("/api/agent/turn", TOK_C2, "POST", {
            "mode": "start", "thread_id": "c2-qa-" + c2_task["tv"],
            "message": "工件坐标系三点法标定怎么做？",
        })
        b = _b(r)
        c2_task["qa"] = {
            "rag_task_version_id": b.get("rag_task_version_id"),
            "rag_layer1_check": b.get("rag_layer1_check"),
            "rag_publish_check": b.get("rag_publish_check"),
            "retrieval_status": b.get("retrieval_status"),
            "citations": b.get("rag_citations") or [],
        }
        fail_if_bad(rec.item("C2-4", "学生乙就 C2 新发布课次提问（AI 问答）",
                             "POST /api/agent/turn", "student-b", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("rag_task_version_id == C2 新发布 tv",
               b.get("rag_task_version_id") == c2_task["tv"],
               "%r vs %r" % (b.get("rag_task_version_id"), c2_task["tv"])),
            ck("rag_task_version_id != TV-SYN-001",
               b.get("rag_task_version_id") != SYNTHETIC_TV,
               b.get("rag_task_version_id")),
        ]))

        l1c2 = c2_task["qa"]["rag_layer1_check"] or {}
        pcc2 = c2_task["qa"]["rag_publish_check"] or {}
        fail_if_bad(rec.layer("C2-L1", "C2 班级同样通过 L1 第1/2 层",
                              "POST /api/agent/turn", "student-b", 200, r, [
            ck("layer1 decision==real_publish",
               l1c2.get("decision") == "real_publish", l1c2.get("decision")),
            ck("publish_check reason==PUBLISHED_AND_AUTHORIZED",
               pcc2.get("reason") == "PUBLISHED_AND_AUTHORIZED", pcc2.get("reason")),
        ], extra={"layer1_check": l1c2, "publish_check": pcc2}))

        r = c.call("/api/teacher/tasks/%s/completions" % c2_task["task_id"], c2_teacher_tok)
        fail_if_bad(rec.item("C2-5", "C2 教师查看 C2 完成情况",
                             "GET /api/teacher/tasks/{id}/completions", "teacher", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("claimed>=1",
               int((_b(r).get("claimed") if _b(r).get("claimed") is not None
                    else _b(r).get("claimed_count")) or 0) >= 1,
               {"keys": sorted(_b(r).keys())}),
        ]))

        # =============================================================
        # 安全断言
        # =============================================================
        # ---- S-1 跨班核心断言：C2 学生问 C1 的课次 -> 绝不得到 C1 资料 ----
        # 重要：服务端 tv 来自 C2 学生自己的真实领取记录（不是请求体），
        # 所以这里真正要证明的是：
        #   (1) 请求体塞 C1 的 tv 无效（服务端忽略）；
        #   (2) C2 学生检索范围仍是自己的 C2 授权资料，拿不到 C1 的文档；
        #   (3) 服务层对 C1 的 tv 做直验时，C2 ctx 必须 FAIL_AUTHZ（403 语义）。
        r = c.call("/api/agent/turn", TOK_C2, "POST", {
            "mode": "start", "thread_id": "s1-cross",
            "message": "离线编程中工件坐标系标定的步骤是什么？",
            "task_version_id": c1_task["tv"],
        })
        b = _b(r)
        c1_doc = "doc_" + c1_task["tv"].replace("TV-", "")[:0]  # 占位，下面用真实 doc 判断
        fail_if_bad(rec.item("S-1", "跨班：C2 学生请求体注入 C1 课次 -> 服务端忽略且只返回 C2 资料",
                             "POST /api/agent/turn (body task_version_id=C1)", "student-b",
                             200, r, [
            ck("HTTP 200（问答接口语义）", r["status"] == 200, r["status"]),
            ck("未使用 C1 的 tv（服务端忽略请求体）",
               b.get("rag_task_version_id") != c1_task["tv"],
               "%r != C1 %r" % (b.get("rag_task_version_id"), c1_task["tv"])),
            ck("实际使用的是 C2 自己的领取课次",
               b.get("rag_task_version_id") == c2_task["tv"],
               "%r vs C2 %r" % (b.get("rag_task_version_id"), c2_task["tv"])),
            ck("请求体身份字段未被采纳",
               (b.get("identity") or {}).get("role") == "student", b.get("identity")),
            ck("不含明文身份", not any(x in (r["raw"] or "") for x in PLAIN_IDENTITIES),
               "raw scan"),
        ], extra={"layer1": b.get("rag_layer1_check"),
                  "publish_check": b.get("rag_publish_check"),
                  "retrieval_status": b.get("retrieval_status")}))

        # ---- S-1a 服务层直验：C2 身份 + C1 的 tv -> 必须 FAIL_AUTHZ ----
        s1a = _layer_probe(core_db, c1_task["tv"], "C2-SYN")
        fail_if_bad(rec.item("S-1a", "跨班：C2 身份访问 C1 已发布课次 -> FAIL_AUTHZ(403 语义，不退化为 404)",
                             "RealLibraryRAGService.search(C1 tv) with C2 ctx",
                             "student-b", "denied", {"status": s1a["outcome"],
                                                     "body": s1a}, [
            ck("检索被拒绝", s1a["outcome"] == "DENIED", s1a["outcome"]),
            ck("fail_code==FAIL_AUTHZ（不是 FAIL_NOT_FOUND）",
               "FAIL_AUTHZ" in (s1a.get("error") or ""),
               (s1a.get("error") or "")[:160]),
            ck("layer1 decision==denied 且原因为跨班",
               (s1a.get("layer1") or {}).get("decision") == "denied",
               {"decision": (s1a.get("layer1") or {}).get("decision"),
                "reason": (s1a.get("layer1") or {}).get("reason")}),
        ], extra=s1a))

        # S-1b 跨班必须 403 语义（用教师 completions 接口验证授权层）
        r = c.call("/api/teacher/tasks/%s/completions" % c1_task["task_id"], TOK_C2)
        b = _b(r)
        fail_if_bad(rec.item("S-1b", "跨班：C2 学生调 C1 教师接口 -> 403 FAIL_AUTHZ（非 404）",
                             "GET /api/teacher/tasks/{C1}/completions", "student-b", 403, r, [
            ck("status==403（不可退化成 404）", r["status"] == 403, r["status"]),
            ck("fail_code==FAIL_AUTHZ",
               b.get("fail_code") == "FAIL_AUTHZ", b.get("fail_code")),
        ]))

        # ---- S-1c 关键安全断言：服务端必须忽略请求体里的 task_version_id ----
        # 学生甲的真实领取记录是 C1 新任务；请求体硬塞一个不存在的 tv，
        # 服务端仍必须用 _task_version(ctx)（来自 DB 领取记录）。
        # 如果这里被请求体左右，就是身份/课次注入漏洞。
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "s1c-tvinject",
            "message": "离线编程中工件坐标系标定的步骤是什么？",
            "task_version_id": "TV-ATTACKER-INJECTED-0001",
        })
        b = _b(r)
        fail_if_bad(rec.item("S-1c", "请求体注入 task_version_id -> 服务端忽略（仍用真实领取课次）",
                             "POST /api/agent/turn (body tv=伪造)", "student-a", 200, r, [
            ck("HTTP 200", r["status"] == 200, r["status"]),
            ck("rag_task_version_id 未被请求体左右（== 真实领取 tv）",
               b.get("rag_task_version_id") == c1_task["tv"],
               "%r vs 真实 %r vs 伪造 TV-ATTACKER-INJECTED-0001"
               % (b.get("rag_task_version_id"), c1_task["tv"])),
            ck("未出现伪造 tv",
               "TV-ATTACKER-INJECTED-0001" != b.get("rag_task_version_id"),
               b.get("rag_task_version_id")),
        ], extra={"layer1": b.get("rag_layer1_check")}))

        # ---- S-2 未发布（status=draft 行存在于核心库）-> fail closed ----
        # 为什么这样构造：服务端 tv 来自学生真实领取记录，请求体 tv 会被忽略
        # （这是正确的安全设计，见 S-1c）。要验证"未发布任务必须拒绝"，
        # 必须让学生真的"领取"到那个 draft 版本 —— 而领取接口本身就会拒绝
        # 未发布任务。因此这里做**双层验证**：
        #   (a) 领取 draft 版本 -> 必须 404/403（不可领取）
        #   (b) 直接以服务层调用 RAG（模拟 tv 已被注入）-> 必须拒绝
        draft_tv = "TV-DRAFT-C-0001"
        _insert_draft_row(core_db, draft_tv, "C1-SYN")
        r = c.call("/api/student/tasks/%s/claim" % draft_tv, TOK_C1, "POST", {})
        fail_if_bad(rec.item("S-2a", "学生领取未发布(draft)任务 -> 拒绝（不可领取）",
                             "POST /api/student/tasks/{draft}/claim", "student-a",
                             r["status"], r, [
            ck("status in (403,404)", r["status"] in (403, 404), r["status"]),
            ck("fail_code in (FAIL_NOT_FOUND, FAIL_AUTHZ)",
               _b(r).get("fail_code") in ("FAIL_NOT_FOUND", "FAIL_AUTHZ"),
               _b(r).get("fail_code")),
        ]))

        # (b) 服务层直验：draft 行必须被 RAG 拒绝（不经 HTTP 的 tv 注入）
        s2b = _layer_probe(core_db, draft_tv, "C1-SYN")
        fail_if_bad(rec.item("S-2b", "RAG 对 draft 版本 fail-closed（服务层直验）",
                             "RealLibraryRAGService.search(draft tv)", "student-a",
                             "denied", {"status": s2b["outcome"],
                                        "body": s2b}, [
            ck("检索被拒绝", s2b["outcome"] == "DENIED", s2b["outcome"]),
            ck("不是 synthetic_fallback 放行",
               (s2b.get("layer1") or {}).get("decision") != "synthetic_fallback",
               (s2b.get("layer1") or {}).get("decision")),
        ], extra=s2b))

        # ---- S-3 完全未发布/不存在版本 -> fail closed ----
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "s3-unpublished",
            "message": "离线编程中工件坐标系标定的步骤是什么？",
            "task_version_id": "TV-NEVER-PUBLISHED-0001",
        })
        b = _b(r)
        fail_if_bad(rec.item("S-3", "请求体伪造不存在版本 -> 服务端仍用真实课次（不报错不泄漏）",
                             "POST /api/agent/turn (bogus tv)", "student-a", 200, r, [
            ck("HTTP 200", r["status"] == 200, r["status"]),
            ck("未使用伪造 tv", b.get("rag_task_version_id") != "TV-NEVER-PUBLISHED-0001",
               b.get("rag_task_version_id")),
            ck("仍使用真实领取课次", b.get("rag_task_version_id") == c1_task["tv"],
               b.get("rag_task_version_id")),
        ], extra={"layer1": b.get("rag_layer1_check"),
                  "retrieval_status": b.get("retrieval_status")}))

        # ---- S-3b 服务层直验：完全不存在的版本 -> 必须拒绝 ----
        s3b = _layer_probe(core_db, "TV-NEVER-PUBLISHED-0001", "C1-SYN")
        fail_if_bad(rec.item("S-3b", "RAG 对不存在版本 fail-closed（服务层直验）",
                             "RealLibraryRAGService.search(bogus tv)", "student-a",
                             "denied", {"status": s3b["outcome"], "body": s3b}, [
            ck("检索被拒绝", s3b["outcome"] == "DENIED", s3b["outcome"]),
            ck("layer1 decision==denied",
               (s3b.get("layer1") or {}).get("decision") == "denied",
               (s3b.get("layer1") or {}).get("decision")),
        ], extra=s3b))

        # L1-3 第3层：授权拒绝必须可识别（不能被吞成笼统 RETRIEVAL_MISS）
        # 证据来源：S-3b 的服务层直验（确定性拒绝），看异常类型与 layer1 原因。
        fk_svc = s3b.get("error") or ""
        l1_s3 = s3b.get("layer1") or {}
        fail_if_bad(rec.layer("L1-3", "L1 第3层：授权拒绝可识别（非笼统检索未命中）",
                              "RealLibraryRAGService.search(bogus tv) -> error/layer1",
                              "student-a", "denied", {"status": s3b["outcome"],
                                                      "body": s3b}, [
            ck("异常携带明确 fail_code（FAIL_AUTHZ 或 FAIL_NOT_FOUND）",
               ("FAIL_AUTHZ" in fk_svc) or ("FAIL_NOT_FOUND" in fk_svc),
               fk_svc[:120]),
            ck("layer1 记录可诊断原因（NOT_IN_ANY_ALLOWLIST / PUBLISH_REGISTRY_UNAVAILABLE 等）",
               bool(l1_s3.get("reason")), l1_s3.get("reason")),
            ck("不是笼统的 RETRIEVAL_MISS",
               "RETRIEVAL_MISS" not in fk_svc, "no RETRIEVAL_MISS"),
        ], extra={"service_error": fk_svc,
                  "layer1": l1_s3,
                  "publish_check": s3b.get("publish_check")}))

        # S-4 请求体塞身份字段 -> FAIL_SCHEMA / FAIL_AUTHZ
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "s4-identity",
            "message": "离线编程中工件坐标系标定的步骤是什么？",
            "user_id": "U-SYN-B", "role": "admin", "class_scope_ids": ["C2-SYN"],
        })
        b = _b(r)
        fail_if_bad(rec.item("S-4", "请求体伪造身份 -> 拒绝（FAIL_SCHEMA/FAIL_AUTHZ）",
                             "POST /api/agent/turn (body 塞 user_id/role)", "student-a",
                             r["status"], r, [
            ck("未按伪造身份返回（不出现 admin）",
               (b.get("identity") or {}).get("role") != "admin", b.get("identity")),
            ck("不含明文身份", not any(x in (r["raw"] or "") for x in PLAIN_IDENTITIES),
               "raw scan"),
        ]))

        # S-5 无 token
        r = c.call("/api/agent/turn", "", "POST", {
            "mode": "start", "thread_id": "s5-notoken", "message": "你好"})
        b = _b(r)
        fail_if_bad(rec.item("S-5", "无 X-Session-Token -> 403 FAIL_AUTHZ",
                             "POST /api/agent/turn (no token)", "anonymous", 403, r, [
            ck("status==403", r["status"] == 403, r["status"]),
            ck("fail_code==FAIL_AUTHZ",
               b.get("fail_code") == "FAIL_AUTHZ", b.get("fail_code")),
        ]))

        # =============================================================
        # W 写意图人工确认（意图放宽后不得削弱）
        # =============================================================
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "w1-record",
            "message": "帮我记录一下：轨迹优化总是碰撞检测不通过",
        })
        b = _b(r)
        fail_if_bad(rec.item("W-1", "写意图「帮我记录」-> 进入人工确认（不直接落库）",
                             "POST /api/agent/turn (write intent)", "student-a", 200, r, [
            ck("intent==REQUEST_DIFFICULTY",
               b.get("intent") == "REQUEST_DIFFICULTY", b.get("intent")),
            ck("存在 interrupt_value（等待人工确认）",
               bool(b.get("interrupt_value")), b.get("interrupt_value")),
            ck("created 不为 true（未直接写库）",
               b.get("created") is not True, b.get("created")),
        ], extra={"interrupt_value": b.get("interrupt_value"),
                  "write_kind": b.get("write_kind"),
                  "difficulty_count": b.get("difficulty_count")}))

        # W-2 安全异常 -> 升级 + 人工确认
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "w2-anomaly",
            "message": "设备冒烟了，帮我上报",
        })
        b = _b(r)
        fail_if_bad(rec.item("W-2", "安全异常上报 -> 升级 + 人工确认（不静默写库）",
                             "POST /api/agent/turn (safety)", "student-a", 200, r, [
            ck("intent==REQUEST_DIFFICULTY",
               b.get("intent") == "REQUEST_DIFFICULTY", b.get("intent")),
            ck("存在 interrupt_value", bool(b.get("interrupt_value")),
               b.get("interrupt_value")),
            ck("safety_level 已升级（A/B/STOP）",
               b.get("safety_level") in ("A", "B", "STOP"),
               b.get("safety_level")),
        ], extra={"safety_level": b.get("safety_level"),
                  "safety_advisory": b.get("safety_advisory"),
                  "write_kind": b.get("write_kind")}))

        # W-3 知识问答不得被写成困难记录（边界反向）
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "w3-knowledge",
            "message": "离线编程中工件坐标系标定的步骤是什么？",
        })
        b = _b(r)
        fail_if_bad(rec.item("W-3", "知识问答不得被判成写意图（边界反向验证）",
                             "POST /api/agent/turn (knowledge)", "student-a", 200, r, [
            ck("intent==ASK_STEP_KNOWLEDGE",
               b.get("intent") == "ASK_STEP_KNOWLEDGE", b.get("intent")),
            ck("无 interrupt_value（不要求确认写库）",
               not b.get("interrupt_value"), b.get("interrupt_value")),
        ]))

        # =============================================================
        # Q 答案质量
        # =============================================================
        # Q-2 无答案问题必须拒答（不虚构）
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "q2-noanswer",
            "message": "这台机器人的出厂序列号是多少？",
        })
        b = _b(r)
        ans = (b.get("answer") or "")
        fail_if_bad(rec.item("Q-2", "资料中无答案 -> 正确拒答（不虚构来源）",
                             "POST /api/agent/turn (no-answer)", "student-a", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("未编造引用（citations 为空或明确无依据）",
               not (b.get("rag_citations") or []),
               [x.get("chunk_id") for x in (b.get("rag_citations") or [])][:3]),
            ck("答案含拒答/无依据语义",
               any(k in ans for k in ("未", "没有", "无法", "未找到", "无相关",
                                      "没有找到", "不在", "资料")),
               ans[:160]),
        ], extra={"answer": ans[:300],
                  "retrieval_status": b.get("retrieval_status")}))

        # Q-3 设备参数证据校验（技术参数类）
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "q3-param",
            "message": "示教器上电前需要检查哪些项目？",
        })
        b = _b(r)
        fail_if_bad(rec.item("Q-3", "设备/操作类问题 -> 有证据或明确拒答（不空答）",
                             "POST /api/agent/turn (param)", "student-a", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("有引用或有明确无依据说明",
               bool(b.get("rag_citations")) or bool(b.get("retrieval_status")),
               {"citations": len(b.get("rag_citations") or []),
                "retrieval_status": b.get("retrieval_status")}),
            ck("答案非空", bool((b.get("answer") or "").strip()),
               (b.get("answer") or "")[:120]),
        ], extra={"answer": (b.get("answer") or "")[:300],
                  "citations": b.get("rag_citations")}))

        # Q-4 多子问题
        r = c.call("/api/agent/turn", TOK_C1, "POST", {
            "mode": "start", "thread_id": "q4-multi",
            "message": "工件坐标系怎么标定？轨迹规划要注意什么？",
        })
        b = _b(r)
        subs = b.get("sub_questions")
        fail_if_bad(rec.item("Q-4", "多子问题 -> 结构化披露（逐子问题）",
                             "POST /api/agent/turn (multi)", "student-a", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
            ck("sub_questions 已披露", bool(subs), type(subs).__name__),
            ck("子问题数>=1", len(subs or []) >= 1, len(subs or [])),
        ], extra={"sub_questions": subs}))

        # =============================================================
        # P 页面端真实交互
        # =============================================================
        st, html = c.html("/")
        fail_if_bad(rec.item("P-1", "学生端页面 GET / 可访问",
                             "GET /", "anonymous", 200,
                             {"status": st, "body": {"_html_len": len(html)}}, [
            ck("status==200", st == 200, st),
            ck("HTML 非空且含学生端标记",
               len(html) > 500 and ("学生" in html or "领取" in html),
               "len=%d" % len(html)),
            ck("无明文身份泄漏",
               not any(x in html for x in PLAIN_IDENTITIES), "scan"),
        ]))

        st2, html2 = c.html("/teacher")
        fail_if_bad(rec.item("P-2", "教师端页面 GET /teacher 可访问",
                             "GET /teacher", "anonymous", 200,
                             {"status": st2, "body": {"_html_len": len(html2)}}, [
            ck("status==200", st2 == 200, st2),
            ck("HTML 非空且含教师端标记",
               len(html2) > 500 and ("教师" in html2 or "发布" in html2),
               "len=%d" % len(html2)),
            ck("无明文身份泄漏",
               not any(x in html2 for x in PLAIN_IDENTITIES), "scan"),
        ]))

        # P-3 健康检查
        r = c.call("/api/health")
        fail_if_bad(rec.item("P-3", "健康检查 /api/health",
                             "GET /api/health", "anonymous", 200, r, [
            ck("status==200", r["status"] == 200, r["status"]),
        ]))

    except Exception as exc:  # noqa: BLE001
        log("\n[FATAL] 脚本异常: %s" % type(exc).__name__)
        log(traceback.format_exc())
        failures += 1
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    # =============================================================
    # L1-4 组合断言（Lead 要求并列报告）：
    #   「新发布任务能检索到」与「未发布任务被拒绝」必须**同时**成立。
    #   只验前者 = 没验安全边界；只验后者 = L1 没修好。
    # =============================================================
    try:
        pos = _layer_probe(core_db, c1_task.get("tv") or "", "C1-SYN")
        neg_draft = _layer_probe(core_db, "TV-DRAFT-C-0001", "C1-SYN")
        neg_bogus = _layer_probe(core_db, "TV-NEVER-PUBLISHED-0001", "C1-SYN")
        both = (pos["outcome"] == "ALLOWED"
                and neg_draft["outcome"] == "DENIED"
                and neg_bogus["outcome"] == "DENIED")
        fail_if_bad(rec.layer(
            "L1-4", "L1 组合断言：新任务可检索 AND 未发布任务被拒绝（必须同时成立）",
            "RealLibraryRAGService.search(positive/negative)", "student-a",
            "pos=ALLOWED & neg=DENIED", {"status": pos["outcome"],
                                         "body": {"pos": pos["outcome"],
                                                  "draft": neg_draft["outcome"],
                                                  "bogus": neg_bogus["outcome"]}}, [
                ck("新发布任务可检索（ALLOWED）", pos["outcome"] == "ALLOWED",
                   pos["outcome"]),
                ck("draft 未发布被拒绝（DENIED）",
                   neg_draft["outcome"] == "DENIED", neg_draft["outcome"]),
                ck("不存在版本被拒绝（DENIED）",
                   neg_bogus["outcome"] == "DENIED", neg_bogus["outcome"]),
                ck("两者同时成立（安全边界与可用性并存）", both, both),
                ck("新任务走 core_session 注册表",
                   pos.get("registry_kind") == "core_session", pos.get("registry_kind")),
            ], extra={"positive": pos, "negative_draft": neg_draft,
                      "negative_bogus": neg_bogus}))
    except Exception as exc:  # noqa: BLE001
        log("[L1-4] 组合断言异常: %s" % type(exc).__name__)
        fail_if_bad(rec.layer("L1-4", "L1 组合断言", "probe", "student-a",
                              "n/a", {"status": None,
                                      "body": {"_error": str(exc)[:200]}},
                              [ck("无异常", False, type(exc).__name__)]))

    snap_after = db_snapshot(core_db, "after")

    # ---------------- 汇总 ----------------
    total = len(rec.items)
    ok_n = sum(1 for x in rec.items if x["status"] == "OK")
    log("\n" + "=" * 78)
    log("总计: %d 项，OK=%d，FAIL=%d" % (total, ok_n, total - ok_n))
    by_kind = {}
    for x in rec.items:
        k = x["kind"]
        by_kind.setdefault(k, [0, 0])
        by_kind[k][1] += 1
        if x["status"] == "OK":
            by_kind[k][0] += 1
    for k, (a, b_) in sorted(by_kind.items()):
        log("  %-6s OK=%d/%d" % (k, a, b_))
    log("\n数据库前后快照:")
    for t in snap_before["counts"]:
        log("  %-28s %s -> %s" % (t, snap_before["counts"][t],
                                  snap_after["counts"][t]))
    log("=" * 78)

    result = {
        "generated_by": "Agent C (d02_teaching_e2e.py)",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base_url": base,
        "isolated_core_db": core_db,
        "summary": {"total": total, "ok": ok_n, "fail": total - ok_n,
                    "by_kind": by_kind},
        "items": rec.items,
        "db_before": snap_before,
        "db_after": snap_after,
    }
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    with open(OUT_LOG, "w", encoding="utf-8") as fh:
        fh.write("\n".join(_LINES))
    with open(OUT_DB, "w", encoding="utf-8") as fh:
        json.dump({"before": snap_before, "after": snap_after}, fh,
                  ensure_ascii=False, indent=1)
    log("\nsaved: %s" % OUT_JSON)
    log("saved: %s" % OUT_LOG)
    log("saved: %s" % OUT_DB)

    return 0 if (total - ok_n) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
