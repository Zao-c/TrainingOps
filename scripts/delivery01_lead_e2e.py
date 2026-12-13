# -*- coding: utf-8 -*-
"""V2-DELIVERY-01 / Lead: 完整教学业务链端到端实测。

十步链路（任务书 §5）：
  1 教师发布课次训练任务
  2 学生登录
  3 学生领取本班任务
  4 学生针对任务提问
  5 Agent 检索授权教学资料
  6 Agent 返回有来源的答案
  7 学生记录训练困难
  8 需要写入时执行人工确认（interrupt -> resume）
  9 教师查看并处理记录
  10 学生查看训练进度

每一步记录：真实入口 / HTTP 状态与响应 / 持久化结果 / 权限与引用 /
           前端可操作情况 / 实际阻塞点。

重要原则：已实现的直接验证；未实现的如实标 BLOCKED 并说明原因，不伪造通过。

用法：
  .venv/Scripts/python.exe scripts/delivery01_lead_e2e.py
输出：
  reports/phase-05/delivery01-lead-e2e.json
  reports/phase-05/delivery01-lead-e2e.md
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

OUT_JSON = os.path.join(ROOT, "reports", "phase-05", "delivery01-lead-e2e.json")
OUT_MD = os.path.join(ROOT, "reports", "phase-05", "delivery01-lead-e2e.md")

TOK_TEACHER = {"X-Session-Token": "demo-teacher-1"}
TOK_C1 = {"X-Session-Token": "demo-student-a"}
TOK_C2 = {"X-Session-Token": "demo-student-b"}


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])


def call(url, path, headers, method="GET", body=None, timeout=180):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url + path, data=data, headers=hdrs, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            payload = json.loads(raw) if raw.strip().startswith(("{", "[")) else raw
            return resp.status, payload, round((time.perf_counter() - t0) * 1000, 1)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw), round((time.perf_counter() - t0) * 1000, 1)
        except Exception:
            return exc.code, raw, round((time.perf_counter() - t0) * 1000, 1)


def main() -> int:
    from src.api.app import V2Application

    tmp = tempfile.mkdtemp(prefix="d01_e2e_")
    app = V2Application(os.path.join(tmp, "biz.db"),
                        os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"))

    # ---- 第 1 步：教师发布课次训练任务 ----
    # 生产代码中**没有**教师发布任务的 HTTP 接口（只有 seed/ORM 写入路径）。
    # 因此本步如实记录：发布能力存在于 seed/ORM 层，缺 HTTP 入口。
    steps = []
    try:
        # 注意：publish_c2_task(db_path) 操作的是**隔离业务库文件**（V2Application 的 db_path），
        # 不是 SQLAlchemy session factory。生产库 assets/real/library.db 由 _assert_not_protected 保护。
        from delivery01_seed_c2_legal_task import publish_c2_task
        pub = publish_c2_task(app.db_path)
        step1 = dict(
            step=1, name="教师发布课次训练任务",
            entry="无 HTTP 接口；走 seed/ORM 发布路径（src/persistence/seed.py 同款）",
            status="PARTIAL",
            detail="已通过 ORM 在隔离库发布 C2 合法任务；缺教师侧 HTTP 发布入口",
            persisted=pub,
            blocker="缺少 POST /api/teacher/publish_task 之类的正式接口",
        )
    except Exception as exc:
        step1 = dict(step=1, name="教师发布课次训练任务", entry="seed/ORM",
                     status="BLOCKED", detail=type(exc).__name__,
                     blocker="发布脚本不可用: " + str(exc)[:200])
    steps.append(step1)

    srv, url = serve(app)
    try:
        # ---- 第 2 步：学生登录（服务端注入身份） ----
        st, p, ms = call(url, "/api/session", TOK_C1)
        steps.append(dict(step=2, name="学生登录（服务端注入身份）",
                          entry="GET /api/session", http=st, latency_ms=ms,
                          status="OK" if st == 200 else "FAIL",
                          detail=(p or {}).get("identity") if isinstance(p, dict) else p,
                          blocker=None))

        # ---- 第 3 步：学生领取本班任务 ----
        st, p, ms = call(url, "/api/lesson", TOK_C1)
        ok3 = st == 200
        steps.append(dict(step=3, name="C1 学生领取本班任务",
                          entry="GET /api/lesson", http=st, latency_ms=ms,
                          status="OK" if ok3 else "FAIL",
                          detail=dict(task_version_id=(p or {}).get("data", {}).get("task_version_id"),
                                      goal=str((p or {}).get("data", {}).get("goal"))[:60]) if ok3 else p,
                          blocker=None if ok3 else "见 detail"))

        # 3b：C2 领取（D5 修复后应同样 200）
        st, p, ms = call(url, "/api/lesson", TOK_C2)
        steps.append(dict(step="3b", name="C2 学生领取本班任务（D5 验证点）",
                          entry="GET /api/lesson", http=st, latency_ms=ms,
                          status="OK" if st == 200 else "FAIL",
                          detail=dict(task_version_id=(p or {}).get("data", {}).get("task_version_id"))
                          if st == 200 else p,
                          blocker=None if st == 200 else "C2 拿不到本班任务"))

        # ---- 第 4/5/6 步：提问 -> 检索 -> 有来源答案 ----
        # 注意：这里用**带疑问词的问句**，因为实测发现纯名词短语（"轨迹规划 碰撞检测"）
        # 会被 DeterministicRouter 判为 UNKNOWN 而不触发检索。这是产品缺陷（已记为 D10），
        # 不是 RAG 权限问题。业务链验收应使用真实学生会说的问句。
        q = "轨迹规划里怎么避免碰撞？"
        st, p, ms = call(url, "/api/agent/turn", TOK_C1, "POST",
                         {"mode": "start", "thread_id": "d01-e2e-c1", "message": q})
        ans = str((p or {}).get("answer") or "")
        cits = (p or {}).get("rag_citations") or []
        steps.append(dict(step=4, name="学生针对任务提问",
                          entry="POST /api/agent/turn", http=st, latency_ms=ms,
                          status="OK" if st == 200 else "FAIL",
                          detail=dict(intent=(p or {}).get("intent"),
                                      retrieval_status=(p or {}).get("retrieval_status"),
                                      data_source=(p or {}).get("data_source")),
                          blocker=None))
        steps.append(dict(step=5, name="Agent 检索授权教学资料",
                          entry="（内部 RAG）", http=st,
                          status="OK" if cits else "FAIL",
                          detail=dict(n_citations=len(cits),
                                      chunk_ids=[c.get("chunk_id") for c in cits][:5]),
                          blocker=None if cits else "无引用"))
        steps.append(dict(step=6, name="Agent 返回有来源的答案",
                          entry="（内部 RAG）", http=st,
                          status="OK" if (ans and cits) else "FAIL",
                          detail=dict(answer_preview=ans[:160], n_cit=len(cits)),
                          blocker=None if (ans and cits) else "答案或引用缺失"))

        # ---- 第 7/8 步：记录困难 + 人工确认 ----
        st, p, ms = call(url, "/api/agent/turn", TOK_C1, "POST",
                         {"mode": "start", "thread_id": "d01-e2e-diff",
                          "message": "第二步还不会，帮我记录"})
        interrupted = bool((p or {}).get("interrupt_value"))
        op_id = str(((p or {}).get("interrupt_value") or {}).get("operation_id") or "")
        steps.append(dict(step=7, name="学生记录训练困难（提案 + 中断等待确认）",
                          entry="POST /api/agent/turn", http=st, latency_ms=ms,
                          status="OK" if interrupted else "FAIL",
                          detail=dict(interrupted=interrupted, operation_id=op_id,
                                      write_kind=(p or {}).get("write_kind")),
                          blocker=None if interrupted else "未产生中断提案"))

        # 确认前：业务库不应有新增
        st_before, before, _ = call(url, "/api/my/records", TOK_C1)
        n_before = len((before or {}).get("records") or []) if isinstance(before, dict) else 0

        st, p, ms = call(url, "/api/agent/turn", TOK_C1, "POST",
                         {"mode": "resume", "thread_id": "d01-e2e-diff",
                          "confirm_action": "CONFIRM"})
        created = (p or {}).get("created")
        steps.append(dict(step=8, name="人工确认后单事务写入",
                          entry="POST /api/agent/turn (mode=resume, CONFIRM)",
                          http=st, latency_ms=ms,
                          status="OK" if (st == 200 and created) else "FAIL",
                          detail=dict(created=created, readback_found=(p or {}).get("readback_found"),
                                      records_before_confirm=n_before),
                          blocker=None if created else "未写入"))

        st_after, after, _ = call(url, "/api/my/records", TOK_C1)
        n_after = len((after or {}).get("records") or []) if isinstance(after, dict) else 0
        steps.append(dict(step="8b", name="确认前后持久化对比",
                          entry="GET /api/my/records", http=st_after,
                          status="OK" if n_after > n_before else "FAIL",
                          detail=dict(before=n_before, after=n_after,
                                      no_write_before_confirm=(n_before == 0)),
                          blocker=None))

        # ---- 第 9 步：教师查看并处理记录 ----
        st, p, ms = call(url, "/api/teacher/difficulties?class_id=C1-SYN", TOK_TEACHER)
        rows = (p or {}).get("data") or (p or {}).get("records") or []
        steps.append(dict(step=9, name="教师查看本班困难记录",
                          entry="GET /api/teacher/difficulties?class_id=C1-SYN",
                          http=st, latency_ms=ms,
                          status="OK" if st == 200 else "FAIL",
                          detail=dict(n_rows=len(rows) if isinstance(rows, list) else rows),
                          blocker=None if st == 200 else str(p)[:200]))

        # ---- 第 10 步：学生查看训练进度 ----
        st, p, ms = call(url, "/api/progress", TOK_C1)
        steps.append(dict(step=10, name="学生查看训练进度",
                          entry="GET /api/progress", http=st, latency_ms=ms,
                          status="OK" if st == 200 else "FAIL",
                          detail=(p or {}).get("data") if isinstance(p, dict) else p,
                          blocker=None if st == 200 else str(p)[:200]))

        # ---- 前端可操作性核查（静态：页面是否真的接了这些 API） ----
        from src.api.main_page import MAIN_HTML
        from src.api.app import STUDENT_HTML
        front = dict(
            main_page_has_agent_turn="/api/agent/turn" in MAIN_HTML,
            main_page_has_lesson="/api/lesson" in MAIN_HTML,
            main_page_has_teacher_difficulties="/api/teacher/difficulties" in MAIN_HTML,
            student_page_has_agent_turn="/api/agent/turn" in STUDENT_HTML,
            student_page_has_progress="/api/progress" in STUDENT_HTML,
            has_publish_task_ui=("publish_task" in MAIN_HTML or "发布任务" in MAIN_HTML),
        )
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    ok = sum(1 for s in steps if s.get("status") == "OK")
    partial = sum(1 for s in steps if s.get("status") == "PARTIAL")
    fail = sum(1 for s in steps if s.get("status") == "FAIL")
    out = dict(generated_for="V2-DELIVERY-01 / Lead E2E",
               generated_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               total_steps=len(steps), ok=ok, partial=partial, fail=fail,
               frontend=front, steps=steps)
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

    lines = ["# V2-DELIVERY-01 · 完整教学业务链端到端实测", "",
             "- 生成时间：%s" % out["generated_at"],
             "- 结论：%d 步中 OK=%d / PARTIAL=%d / FAIL=%d" % (len(steps), ok, partial, fail),
             "", "| 步 | 环节 | 入口 | HTTP | 状态 | 说明 |", "|---|---|---|---|---|---|"]
    for s in steps:
        d = s.get("detail")
        dtxt = json.dumps(d, ensure_ascii=False)[:150] if not isinstance(d, str) else d[:150]
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            s.get("step"), s.get("name"), str(s.get("entry"))[:40],
            s.get("http"), s.get("status"), dtxt.replace("|", "/")))
    lines += ["", "## 前端接线核查", "", "```json",
              json.dumps(front, ensure_ascii=False, indent=1), "```"]
    with open(OUT_MD, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

    print("=== E2E 十步 ===")
    for s in steps:
        print("  [%-7s] step %-4s %-34s http=%s" % (
            s.get("status"), s.get("step"), str(s.get("name"))[:34], s.get("http")))
    print("\nOK=%d PARTIAL=%d FAIL=%d" % (ok, partial, fail))
    print("saved:", OUT_JSON)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
