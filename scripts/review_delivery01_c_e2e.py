"""Agent C · V2-DELIVERY-01 · 端到端教学业务链实测（真实 HTTP + 隔离数据）。

业务链（任务书要求）：
  教师发布任务 → 学生登录 → 学生领取任务 → 学生提问 → Agent 检索授权资料
  → 返回有来源答案 → 学生记录困难 → 人工确认写入 → 教师查看处理 → 学生看进度

每一步记录：真实入口 / HTTP 状态与响应 / 持久化结果 / 权限与引用 /
            前端可操作 / 阻塞点。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.app import V2Application, make_server
from src.persistence import (make_engine, make_session_factory, init_db,
                             seed_synthetic_p01)
from src.persistence.models import PublishedTaskRow
from src.persistence.seed import SYN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB_PROD = os.path.join(ROOT, "assets", "real", "library.db")
STEPS = []


def step(no, name, entry, http, persisted, authz, frontend, blocker, extra=None):
    rec = {"step": no, "name": name, "entry": entry, "http": http,
           "persisted": persisted, "authz_and_citation": authz,
           "frontend": frontend, "blocker": blocker}
    if extra:
        rec["extra"] = extra
    STEPS.append(rec)
    print("\n[STEP %d] %s" % (no, name))
    print("  entry :", entry)
    print("  http  :", http)
    print("  db    :", persisted)
    print("  authz :", authz)
    print("  fe    :", frontend)
    print("  block :", blocker)


def call(base, path, token, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"X-Session-Token": token, "Content-Type": "application/json"}
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return {"status": resp.status, "body": json.loads(raw)}
            except Exception:
                return {"status": resp.status, "body": {"_raw": raw[:300]}}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            b = json.loads(raw)
        except Exception:
            b = {"_raw": raw[:300]}
        return {"status": exc.code, "body": b}
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "error": type(exc).__name__ + ": " + str(exc)}


def q(s):
    return urllib.parse.quote(s)


def db_counts(core_db):
    import sqlite3
    con = sqlite3.connect(core_db)
    try:
        out = {}
        for t in ("published_tasks", "training_runs", "difficulty_records",
                  "audit_records", "enrollments"):
            try:
                out[t] = con.execute("select count(*) from " + t).fetchone()[0]
            except Exception as exc:  # noqa: BLE001
                out[t] = "ERR:" + type(exc).__name__
        return out
    finally:
        con.close()


def main():
    os.makedirs(EVID, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="e2e-")
    lib_copy = os.path.join(tmp, "lib.db")
    shutil.copy2(LIB_PROD, lib_copy)
    os.environ["V2_LIBRARY_DB"] = lib_copy
    core = os.path.join(tmp, "core.db")
    ckpt = os.path.join(tmp, "ckpt.db")
    trace = os.path.join(tmp, "trace.jsonl")

    eng = make_engine("sqlite:///" + core.replace("\\", "/"))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    before = db_counts(core)

    app = V2Application(core, ckpt, trace, rag_source="library")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    out = {"base_url": base, "isolated_core_db": core,
           "library_copy": lib_copy, "db_before": before,
           "note": "生产 assets/real/library.db 只读，实验全在副本"}
    try:
        # ---------- STEP 1 教师发布任务 ----------
        r_pub = call(base, "/api/session", "demo-teacher-1")
        published_rows = before.get("published_tasks")
        # 尝试找发布入口
        candidates = ["/api/task/publish", "/api/teacher/publish", "/api/lesson/publish"]
        probe = {}
        for p in candidates:
            rr = call(base, p, "demo-teacher-1", "POST",
                      {"task_version_id": "TV-SYN-NEW", "class_id": "C1-SYN"})
            probe[p] = rr["status"]
        # 通过 ORM 模拟"发布"（唯一可行路径）
        with sf() as s:
            s.add(PublishedTaskRow(
                task_version_id="TV-SYN-E2E-001", published_task_id="PT-SYN-E2E-001",
                class_id="C1-SYN", goal="E2E 实测任务：轨迹规划练习",
                steps_json=json.dumps([
                    {"step_no": 1, "title": "读取任务书", "detail": "确认工件坐标系"},
                    {"step_no": 2, "title": "轨迹规划", "detail": "在仿真软件中绘制路径"},
                ], ensure_ascii=False),
                material_refs_json=json.dumps(["EV-SYN-001", "EV-SYN-002"],
                                              ensure_ascii=False),
                version=1))
            s.commit()
        after_pub = db_counts(core)
        step(1, "教师发布任务",
             "候选 API 探针 %s + ORM 写入 PublishedTaskRow" % candidates,
             {"session": r_pub["status"], "publish_probe": probe},
             {"published_tasks": after_pub.get("published_tasks")},
             "无授权问题（教师身份 teacher-1 仅 C1-SYN）",
             "教师页 /teacher 无发布按钮",
             "**阻塞：全仓库无发布 API**，只能 ORM 写入",
             extra={"publish_api_exists": False})

        # ---------- STEP 2 学生登录 ----------
        r_login = call(base, "/api/session", "demo-student-a")
        ident = (r_login.get("body") or {}).get("identity") or {}
        step(2, "学生登录", "GET /api/session（X-Session-Token: demo-student-a）",
             {"status": r_login["status"], "identity": ident},
             {"enrollments": before.get("enrollments")},
             "身份由服务端会话表注入，客户端不能提交 user_id/role",
             "学生页顶部会话下拉框可选",
             "无（演示会话表，非生产鉴权）")

        # ---------- STEP 3 学生领取任务 ----------
        r_lesson = call(base, "/api/lesson", "demo-student-a")
        lb = r_lesson.get("body") or {}
        tv_served = ((lb.get("data") or {}).get("task_version_id"))
        step(3, "学生领取任务",
             "GET /api/lesson（默认路径，服务端按 scope 取 version 最大行）",
             {"status": r_lesson["status"], "task_version_id": tv_served,
              "ok": lb.get("ok")},
             {"training_runs": before.get("training_runs")},
             "class_scope_ids=[C1-SYN]，只返回本班任务",
             "学生页「1 今天要做什么」按钮",
             "**阻塞：无「领取」动作**，TrainingRun 由 seed 预绑定，"
             "且返回的是 seed 任务 TV-SYN-001 而非刚发布的 TV-SYN-E2E-001"
             if tv_served != "TV-SYN-E2E-001" else "无",
             extra={"served_task_version": tv_served,
                    "newly_published": "TV-SYN-E2E-001",
                    "picked_new": tv_served == "TV-SYN-E2E-001"})

        # ---------- STEP 4 学生提问 ----------
        turn = call(base, "/api/agent/turn", "demo-student-a", "POST",
                    {"message": "轨迹规划里怎么避免碰撞？", "thread_id": "TH-E2E-001"})
        tb = turn.get("body") or {}
        step(4, "学生提问", "POST /api/agent/turn",
             {"status": turn["status"], "intent": tb.get("intent"),
              "ok": tb.get("ok"), "fail_code": tb.get("fail_code")},
             {"difficulty_records": db_counts(core).get("difficulty_records")},
             "身份服务端注入；请求体不含身份字段",
             "学生页「2 查当前课次资料」/「6 继续追问」",
             "无" if turn["status"] == 200 else "提问失败",
             extra={"answer_head": str(tb.get("answer") or "")[:200]})

        # ---------- STEP 5 Agent 检索授权资料 ----------
        mats = call(base, "/api/materials?q=%s&top_k=3" % q("轨迹规划"), "demo-student-a")
        mb = mats.get("body") or {}
        evidences = ((mb.get("data") or {}).get("evidences") or [])
        step(5, "Agent 检索授权资料",
             "GET /api/materials（工具 search_lesson_materials）",
             {"status": mats["status"], "n_evidence": len(evidences)},
             "只读，无持久化",
             "evidences=%s" % json.dumps(
                 [e.get("evidence_id") for e in evidences], ensure_ascii=False),
             "学生页「检索已授权课程资料」",
             "无" if evidences else "未检索到证据")

        # ---------- STEP 6 返回有来源答案 ----------
        rag = call(base, "/api/rag/library?q=%s&limit=3" % q("示教器"), "demo-student-a")
        rb = rag.get("body") or {}
        chunks = (rb.get("result") or {}).get("chunks") or rb.get("chunks") or []
        step(6, "返回有来源答案",
             "GET /api/rag/library（真实库检索，带 doc_id/页码溯源）",
             {"status": rag["status"], "n_chunks": len(chunks),
              "keys": sorted(rb.keys())[:8]},
             "只读，无持久化",
             "chunk_ids=%s" % json.dumps(
                 [c.get("chunk_id") for c in chunks][:3], ensure_ascii=False),
             "学生页「2 查当前课次资料」",
             "生产默认 citation_only：answer 字段只给引用清单，不生成正文"
             if not chunks else "无",
             extra={"chunk_doc_ids": sorted({c.get("doc_id") for c in chunks})[:5]})

        # ---------- STEP 7 学生记录困难 ----------
        pre = db_counts(core)
        prop = call(base, "/api/agent/turn", "demo-student-a", "POST",
                    {"message": "第二步我还是不会，帮我记一下", "thread_id": "TH-E2E-002"})
        pb = prop.get("body") or {}
        mid = db_counts(core)
        interrupted = bool(pb.get("interrupted") or pb.get("needs_confirmation")
                           or pb.get("proposal"))
        step(7, "学生记录困难（提案）",
             "POST /api/agent/turn（意图 REQUEST_DIFFICULTY → interrupt）",
             {"status": prop["status"], "interrupted": interrupted,
              "keys": sorted(pb.keys())},
             {"before": pre.get("difficulty_records"),
              "after": mid.get("difficulty_records"),
              "no_write_before_confirm": pre.get("difficulty_records") == mid.get("difficulty_records")},
             "提案不写业务表（F01 语义）",
             "学生页「4 请求记录困难」",
             "无" if interrupted else "未产生提案中断",
             extra={"intent": pb.get("intent"),
                    "interrupt_value": pb.get("interrupt_value"),
                    "operation_id": pb.get("operation_id"),
                    "answer": str(pb.get("answer") or "")[:200]})

        # ---------- STEP 8 人工确认写入 ----------
        # 从提案里取 operation_id
        op_id = None
        for src in (pb.get("proposal"), pb):
            if isinstance(src, dict):
                op_id = src.get("operation_id") or op_id
        # mode=resume 是必需字段：/api/agent/turn 的 mode 缺省为 start，
        # 不带 resume 会重开一轮新对话而不是恢复 interrupt（实测踩坑）。
        confirm_body = {"mode": "resume", "thread_id": "TH-E2E-002",
                        "confirm_action": "CONFIRM"}
        if op_id:
            confirm_body["operation_id"] = op_id
        conf = call(base, "/api/agent/turn", "demo-student-a", "POST", confirm_body)
        cb = conf.get("body") or {}
        post = db_counts(core)
        step(8, "人工确认写入",
             "POST /api/agent/turn（Command(resume) CONFIRM → 单事务写）",
             {"status": conf["status"], "keys": sorted(cb.keys())},
             {"difficulty_records": post.get("difficulty_records"),
              "audit_records": post.get("audit_records"),
              "wrote": (post.get("difficulty_records") or 0) > (pre.get("difficulty_records") or 0)},
             "服务端身份 + 单事务 + operation_id 幂等",
             "学生页「5a 确认保存」",
             "无" if (post.get("difficulty_records") or 0) > (pre.get("difficulty_records") or 0)
             else "**确认后未写入**（见下方 raw）",
             extra={"raw_head": json.dumps(cb, ensure_ascii=False)[:600]})

        # ---------- STEP 9 教师查看处理 ----------
        td = call(base, "/api/teacher/difficulties?class_id=C1-SYN", "demo-teacher-1")
        tdb = td.get("body") or {}
        step(9, "教师查看处理",
             "GET /api/teacher/difficulties?class_id=C1-SYN",
             {"status": td["status"], "count": tdb.get("count"),
              "verified_count": tdb.get("verified_count")},
             "只读",
             "教师仅 C1-SYN scope；records[*].status 恒 student_reported（F09）",
             "教师页困难列表 + 核验按钮",
             "无" if td["status"] == 200 else "教师查看失败",
             extra={"records": json.dumps(tdb.get("records"), ensure_ascii=False)[:400]})

        # 教师核验
        rec_id = None
        for rec in (tdb.get("records") or []):
            rec_id = rec.get("record_id")
            break
        if rec_id:
            v = call(base, "/api/teacher/verify_difficulty", "demo-teacher-1", "POST",
                     {"record_id": rec_id, "training_run_id": SYN["run_a"],
                      "class_id": "C1-SYN", "verdict": "teacher_verified",
                      "comment": "E2E 核验", "operation_id": "OP-E2E-VERIFY-001"})
            step(9.1, "教师核验写入", "POST /api/teacher/verify_difficulty",
                 {"status": v["status"], "body": json.dumps(v.get("body"), ensure_ascii=False)[:300]},
                 "核验落独立表，不改学生自报状态",
                 "教师仅本班可写",
                 "教师页核验按钮",
                 "无" if v["status"] == 200 else "核验失败")

        # ---------- STEP 10 学生看进度 ----------
        my = call(base, "/api/my/records", "demo-student-a")
        myb = my.get("body") or {}
        prog = call(base, "/api/progress", "demo-student-a")
        step(10, "学生看进度",
             "GET /api/my/records + GET /api/progress",
             {"my_records": my["status"], "progress": prog["status"],
              "count": myb.get("count"), "verified_count": myb.get("verified_count")},
             {"difficulty_records": db_counts(core).get("difficulty_records")},
             "学生只能读自己的 TrainingRun（_run_id 服务端映射）",
             "学生页「8 查看我的困难与教师反馈」",
             "进度为硬编码文本（repository.py:83），非真实计算",
             extra={"records": json.dumps(myb.get("records"), ensure_ascii=False)[:500],
                    "progress_body": json.dumps((prog.get("body") or {}).get("data"),
                                                ensure_ascii=False)[:300]})

        out["steps"] = STEPS
        out["db_after"] = db_counts(core)
        out["trace_exists"] = os.path.exists(trace)
        with open(os.path.join(EVID, "e2e-chain.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print("\n===== DB BEFORE =====", json.dumps(before, ensure_ascii=False))
        print("===== DB AFTER  =====", json.dumps(out["db_after"], ensure_ascii=False))
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
