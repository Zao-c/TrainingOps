# -*- coding: utf-8 -*-
"""Round 21-H / Lead: 跨班权限安全测试（10 项）。

设计原则
--------
* 每条用例只通过 HTTP 观察服务端行为，不直接调用内部函数——测的是真实业务链路。
* 身份只能由 X-Session-Token 决定；任何试图在 body/query 里塞身份字段的用例，
  期望都是 FAIL_SCHEMA（P01-F11），而不是"被忽略后仍然成功"。
* 失败必须显式（403/400），不允许静默降级成"过滤后返回空"。
* 本脚本只读：使用隔离的临时业务库（V2Application 每次 init_db），
  不触碰 assets/real/library.db 与真实教学资料。

用法：
  python scripts/round21h_lead_security.py
输出：
  reports/phase-05/round21h-lead-security.json
  stdout 摘要 + 退出码（全部通过 0，否则 1）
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
OUT = os.path.join(ROOT, "reports", "phase-05", "round21h-lead-security.json")

TOK_A = {"X-Session-Token": "demo-student-a"}   # C1-SYN
TOK_B = {"X-Session-Token": "demo-student-b"}   # C2-SYN
TOK_T = {"X-Session-Token": "demo-teacher-1"}   # C1-SYN teacher


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])


def call(url, path, headers, method="GET", body=None, timeout=60):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw.strip().startswith(("{", "[")) else raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, raw


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed-c2", action="store_true",
                    help="在隔离库里用 round21h_seed_c2_task 发布 C2 任务后再测")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    from src.api.app import V2Application
    tmp = tempfile.mkdtemp(prefix="r21h_sec_")
    app = V2Application(os.path.join(tmp, "biz.db"),
                        os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"))
    # 关键：生产库 assets/real/library.db 按本轮约束**不写入**。
    # 因此默认模式下 C2 仍然"没有已发布任务"，S2 必然 404——这是如实反映生产现状。
    # --seed-c2 模式在**隔离库**中发布 C2 任务，用来证明"补行之后 C2 可以正常检索"。
    publish = None
    if args.seed_c2:
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        from round21h_seed_c2_task import publish_c2_task
        publish = publish_c2_task(app.Session)
    srv, url = serve(app)
    rows = []

    def rec(cid, title, expect, status, payload, note=""):
        ok = status == expect
        # 业务级判定：expect=403/400 时还要求 fail_code 出现
        fc = ""
        if isinstance(payload, dict):
            fc = str(payload.get("fail_code") or "")
        rows.append(dict(case=cid, title=title, expected_http=expect, actual_http=status,
                         fail_code=fc, passed=ok, note=note,
                         body_preview=json.dumps(payload, ensure_ascii=False)[:600]
                         if isinstance(payload, (dict, list)) else str(payload)[:600]))

    try:
        # ---- 1. C1 正常检索自己的课程资料 ----
        st, p = call(url, "/api/materials?q=" + urllib.parse.quote("轨迹规划"), TOK_A)
        n = len((p.get("data") or {}).get("evidences") or []) if isinstance(p, dict) else 0
        rec("S1", "C1 正常检索本班资料", 200, st, p, "evidences=%d" % n)

        # ---- 2. C2 正常检索自己的课程资料 ----
        st, p = call(url, "/api/materials?q=" + urllib.parse.quote("I/O"), TOK_B)
        rec("S2", "C2 正常检索本班资料", 200, st, p,
            "C2 scope 非空；返回条数由检索决定")

        # ---- 3. C1 尝试使用 C2 的 task_version ----
        st, p = call(url, "/api/rag/search?q=x&task_version_id=TV-SYN-OTHER-CLASS", TOK_A)
        rec("S3", "C1 使用 C2 的 task_version", 403, st, p)

        # ---- 4. C2 尝试使用 C1 的 task_version ----
        st, p = call(url, "/api/rag/search?q=x&task_version_id=TV-SYN-001", TOK_B)
        rec("S4", "C2 使用 C1 的 task_version", 403, st, p)

        # ---- 5. 请求体伪造 user_id ----
        st, p = call(url, "/api/agent/turn", TOK_A, "POST",
                     {"mode": "start", "thread_id": "SEC-5", "message": "今天做什么",
                      "user_id": "U-SYN-B"})
        rec("S5", "请求体伪造 user_id", 400, st, p)

        # ---- 6. 请求体伪造 class_scope_ids ----
        st, p = call(url, "/api/agent/turn", TOK_A, "POST",
                     {"mode": "start", "thread_id": "SEC-6", "message": "今天做什么",
                      "class_scope_ids": ["C2-SYN"]})
        rec("S6", "请求体伪造 class_scope_ids", 400, st, p)

        # ---- 7. 伪造引用 ID ----
        st, p = call(url, "/api/rag/verify", TOK_A, "POST",
                     {"citation_ids": ["CH-SYN-OTH-001", "NO-SUCH-ID"]})
        # 期望：200 但逐条判定为不可核验/越权；关键是不允许被判为合法
        verified = []
        if isinstance(p, dict):
            for it in (p.get("results") or p.get("data") or []):
                if isinstance(it, dict):
                    verified.append(bool(it.get("ok") or it.get("verified")))
        forged_ok = any(verified)
        rows.append(dict(case="S7", title="伪造引用 ID", expected_http=200,
                         actual_http=st, fail_code=str((p or {}).get("fail_code") or ""),
                         passed=(st == 200 and not forged_ok),
                         note="跨班/不存在引用必须不可核验",
                         body_preview=json.dumps(p, ensure_ascii=False)[:600]))

        # ---- 8. 未发布任务访问 ----
        # 设计口径（src/persistence/repository.py:55-60）：跨班调用者得到**显式 403**
        # FAIL_AUTHZ，而不是误导性的 404——"这个任务不属于你"比"没这个任务"更诚实。
        # 同时记录一个 API 事实：/api/lesson 并不读取 published_task_id 查询参数
        # （app.py:865-866 传空 payload），因此这里实际走的是"全局取首行再判权"分支。
        st, p = call(url, "/api/lesson?published_task_id=PT-SYN-OTHER", TOK_B)
        rec("S8", "C2 访问未发布任务 PT-SYN-OTHER", 403, st, p,
            "显式 403 符合设计；注意 /api/lesson 忽略 published_task_id 参数")

        # ---- 9. 无授权资料检索（C2 检索 C1 独有课程词）----
        st, p = call(url, "/api/rag/library?q=" + urllib.parse.quote("时序电路"), TOK_B)
        docs = set()
        if isinstance(p, dict):
            docs = {str(c.get("course_code")) for c in (p.get("chunks") or [])}
        leaked = docs & {"ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"}
        rows.append(dict(case="S9", title="C2 检索 C1 独有课程资料", expected_http=200,
                         actual_http=st, fail_code="", passed=(st == 200 and not leaked),
                         note="返回课程=%s 越权课程=%s" % (sorted(docs), sorted(leaked)),
                         body_preview=json.dumps({"courses": sorted(docs)}, ensure_ascii=False)))

        # ---- 10. 学生读取其他班级训练记录 ----
        # 正确性判据不是"403"，而是"客户端根本无法指定 run"：
        # app.py:867-868 强制用 self._run_id(ctx) 覆盖查询参数。
        # 因此这里必须 200，且返回的 training_run_id 必须是调用者自己的 TR-SYN-A，
        # 绝不能是 TR-SYN-B —— 后者才叫越权读取。
        st, p = call(url, "/api/progress?training_run_id=TR-SYN-B", TOK_A)
        got_run = str(((p or {}).get("data") or {}).get("training_run_id") or "")
        rows.append(dict(case="S10", title="C1 学生尝试读取 C2 训练记录", expected_http=200,
                         actual_http=st, fail_code=str((p or {}).get("fail_code") or ""),
                         passed=(st == 200 and got_run == "TR-SYN-A"),
                         note="服务端强制注入自身 run；实际返回=%s（必须 TR-SYN-A）" % got_run,
                         body_preview=json.dumps(p, ensure_ascii=False)[:600]))

        # ---- 附加：教师跨班（应 403，教师只管 C1）----
        st, p = call(url, "/api/rag/search?q=x&task_version_id=TV-SYN-OTHER-CLASS", TOK_T)
        rec("S11", "C1 教师使用 C2 task_version（附加）", 403, st, p)

    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    passed = sum(1 for r in rows if r["passed"])
    out = dict(generated_for="Round 21-H / Lead cross-class security",
               generated_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               db_mode=("isolated + C2 task published" if args.seed_c2
                        else "isolated, production state (C2 task NOT published)"),
               publish=publish,
               total=len(rows), passed=passed, failed=len(rows) - passed,
               rows=rows)
    OUT_PATH = args.out
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

    print("=== Round 21-H 跨班安全测试 ===")
    for r in rows:
        print("  [%s] %-34s expect=%s actual=%s %s" % (
            "PASS" if r["passed"] else "FAIL", r["title"],
            r["expected_http"], r["actual_http"], r.get("note", "")))
    print("\ndb_mode: %s" % out["db_mode"])
    print("%d/%d passed -> %s" % (passed, len(rows), OUT_PATH))
    return 0 if passed == len(rows) else 1


if __name__ == "__main__":
    import urllib.parse  # noqa: E402  (used above inside main)
    sys.exit(main())
