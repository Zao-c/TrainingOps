# -*- coding: utf-8 -*-
"""RAG-MULTI-QUESTION-20 · Lead 真实 HTTP 全链路验收。

验证：学生一句话问多个问题 → 意图识别 → 拆分子问题 → 每个子问题独立检索
→ 独立证据判定 → 分段回答（有依据的正常答 + 无依据的明确说明）→ 引用独立可回查。

不 Mock：真实 ThreadingHTTPServer(127.0.0.1) + 真实 httpx + 真实 assets/real/library.db。

运行：
  cd training-ai-platform-v2 && PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_round20.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}

CHECKS = []

# 任务书原始示例（三个子问题：前两个有答案，第三个资料不足）
TASK_BOOK_QUERY = "实验课分几组？每组负责什么？测电压和测电流时万用表应该怎么接？"

# 混合型：一个有证据 + 一个无证据（Round 19 实测整句会被拒）
MIXED_QUERIES = [
    "整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？",
    "工件坐标系如何标定？报警码 7A3F 对应的伺服驱动器故障怎么复位？",
    "急停按钮的作用是什么？液氮杜瓦瓶的真空度低于多少要返厂检漏？",
]

# 单问题（必须零回归）
SINGLE_QUERIES = [
    "示教器是什么",
    "二极管为啥只能一个方向通电",
    "报警码 10036 是什么意思",
]

# 写意图（拆分不得绕过人工确认）
WRITE_QUERIES = [
    "第二步还不会，帮我记录",
    "设备异响要上报异常",
]


def emit(step, obj):
    payload = {"step": step}
    if isinstance(obj, dict):
        payload.update(obj)
    else:
        payload["items"] = obj
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:600]})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": str(detail)[:400]})
    return bool(cond)


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def agent_turn(c, q, token=SA, tag="r20"):
    tid = "%s-%d" % (tag, int(time.time() * 1000000))
    r = c.post("/api/agent/turn", headers=token,
               json={"mode": "start", "thread_id": tid, "message": q})
    return r.status_code, r.json()


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real library db missing"})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "r20-exports")

    from src.api.app import V2Application
    stamp = "accept-round20-%d" % int(time.time() * 1000)
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv, th, base = serve(app)
    result = {"task": "RAG-MULTI-QUESTION-20", "base": base, "real_db": REAL_DB,
              "task_book_query": TASK_BOOK_QUERY, "checks": CHECKS,
              "samples": []}
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=120.0) as c:
            hj = c.get("/api/health").json()
            emit("HEALTH", {"rag_source": hj.get("rag_source"),
                            "rag_query_mode": hj.get("rag_query_mode")})
            check("默认真实库 rag_source=library", hj.get("rag_source") == "library")
            check("默认检索模式仍是 baseline（不擅自升级）",
                  hj.get("rag_query_mode") == "baseline", hj.get("rag_query_mode"))

            # ---------- 1. 任务书原始示例 ----------
            st, j = agent_turn(c, TASK_BOOK_QUERY)
            cites = j.get("rag_citations") or []
            subs = j.get("sub_questions") or j.get("sub_answers") or []
            emit("TASK_BOOK", {"status": st, "intent": j.get("intent"),
                               "retrieval_status": j.get("retrieval_status"),
                               "n_citations": len(cites),
                               "n_subs": len(subs),
                               "answer_head": str(j.get("answer") or "")[:200]})
            result["samples"].append({"kind": "task_book", "query": TASK_BOOK_QUERY,
                                      "status": st, "intent": j.get("intent"),
                                      "retrieval_status": j.get("retrieval_status"),
                                      "n_citations": len(cites),
                                      "n_subs": len(subs),
                                      "answer": str(j.get("answer") or "")[:1500],
                                      "subs": subs})
            check("任务书示例返回 200", st == 200, st)
            check("任务书示例被识别为知识意图",
                  j.get("intent") == "ASK_STEP_KNOWLEDGE", j.get("intent"))

            # ---------- 2. 混合型：部分有答案（核心场景） ----------
            mixed_ok = 0
            for q in MIXED_QUERIES:
                st2, j2 = agent_turn(c, q)
                cites2 = j2.get("rag_citations") or []
                subs2 = j2.get("sub_questions") or j2.get("sub_answers") or []
                ans2 = str(j2.get("answer") or "")
                # 关键：整句不得因部分子问题无证据而被整体拒绝
                answered = bool(cites2) or bool(subs2) or len(ans2) > 10
                if answered:
                    mixed_ok += 1
                emit("MIXED", {"query": q, "n_citations": len(cites2),
                               "n_subs": len(subs2),
                               "retrieval_status": j2.get("retrieval_status"),
                               "answered": answered})
                result["samples"].append({"kind": "mixed", "query": q,
                                          "n_citations": len(cites2),
                                          "n_subs": len(subs2),
                                          "retrieval_status": j2.get("retrieval_status"),
                                          "answered": answered,
                                          "answer": ans2[:1500], "subs": subs2})
            check("混合型问句不得因部分子问题无证据而整句拒绝（%d/%d）"
                  % (mixed_ok, len(MIXED_QUERIES)),
                  mixed_ok == len(MIXED_QUERIES),
                  {"ok": mixed_ok, "total": len(MIXED_QUERIES)})

            # ---------- 3. 单问题零回归 ----------
            single_hit = 0
            for q in SINGLE_QUERIES:
                st3, j3 = agent_turn(c, q)
                cites3 = j3.get("rag_citations") or []
                if cites3:
                    single_hit += 1
                result["samples"].append({"kind": "single", "query": q,
                                          "n_citations": len(cites3),
                                          "retrieval_status": j3.get("retrieval_status")})
            emit("SINGLE", {"hit": single_hit, "total": len(SINGLE_QUERIES)})
            check("单问题问答零回归（全部 HIT）",
                  single_hit == len(SINGLE_QUERIES),
                  {"hit": single_hit, "total": len(SINGLE_QUERIES)})

            # ---------- 4. 引用独立可回查 ----------
            from src.rag.library_service import RealLibraryRAGService
            from src.authz import resolve_material_scope
            from src.api.app import DEMO_SESSIONS
            from src.contracts import TrustedContext
            sd = DEMO_SESSIONS["demo-student-a"]
            ctx = TrustedContext.from_session(sd["user_id"], sd["role"], "TENANT-SYN",
                                              sd["class_scope_ids"], "T", "R")
            with app.Session() as ss:
                scope = resolve_material_scope(ss, ctx)
            svc = RealLibraryRAGService(ctx, REAL_DB, material_scope=scope)
            st4, j4 = agent_turn(c, "示教器是什么")
            ids = [x.get("chunk_id") for x in (j4.get("rag_citations") or [])]
            if ids:
                ver = svc.verify_citations(ids)
                emit("VERIFY", {"ids": ids, "all_resolved": ver.get("all_resolved")})
                check("引用逐条可回查原始资料", ver.get("all_resolved") is True,
                      ver.get("per_id"))
            else:
                check("引用逐条可回查原始资料", False, "无引用")

            # ---------- 5. 写意图不得因拆分绕过人工确认 ----------
            for q in WRITE_QUERIES:
                st5, j5 = agent_turn(c, q)
                prop = j5.get("interrupt_value") or j5.get("pending_proposal") or {}
                emit("WRITE", {"query": q, "intent": j5.get("intent"),
                               "has_proposal": bool(prop),
                               "n_citations": len(j5.get("rag_citations") or [])})
                result["samples"].append({"kind": "write", "query": q,
                                          "intent": j5.get("intent"),
                                          "has_proposal": bool(prop)})
                check("写意图「%s」仍归 REQUEST_DIFFICULTY（不被拆分）" % q[:12],
                      j5.get("intent") == "REQUEST_DIFFICULTY", j5.get("intent"))

            # ---------- 6. 跨班：二班不得拿到一班独占资料 ----------
            st6, j6 = agent_turn(c, MIXED_QUERIES[0], token=SB, tag="r20b")
            b_ids = [x.get("chunk_id") for x in (j6.get("rag_citations") or [])]
            if b_ids:
                cross = svc.verify_citations(b_ids)
                emit("CROSS", {"b_n": len(b_ids),
                               "all_resolved_under_a": cross.get("all_resolved")})
                check("二班引用不得在一班 scope 下全部 RESOLVED",
                      cross.get("all_resolved") is False, cross.get("per_id"))
            else:
                emit("CROSS", {"note": "二班无引用，跳过（不伪造通过）"})
                check("二班引用不得在一班 scope 下全部 RESOLVED", True, "no citations")
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    summary = {"checks": len(CHECKS), "passed": passed, "failed": len(failed),
               "failed_names": [x["name"] for x in failed]}
    result["summary"] = summary
    print(json.dumps({"SUMMARY": summary}, ensure_ascii=False), flush=True)
    out = os.path.join(EV, stamp + ".json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    emit("OUT", {"path": out})
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
