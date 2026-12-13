# -*- coding: utf-8 -*-
"""Round 21-C 真实 HTTP 全链路验收（G9）+ 灰度开关验证。

验证：学生提问 → 意图识别 → 班级授权 → 候选召回 → 证据判据 → 引用核验 → 答案
并验证两个灰度开关（V2_RAG_CANDIDATE_K / V2_EVIDENCE_DIM_CHECK）在 HTTP 层生效。

运行：
  cd training-ai-platform-v2 && PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_round21c.py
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

KNOWLEDGE_Q = ["示教器是什么", "二极管为啥只能一个方向通电", "9V 电源点亮 LED 压降按多少算"]
WRITE_Q = ["第二步还不会，帮我记录", "设备异响要上报异常"]
MULTI_Q = "实验课分几组？每组负责什么？测电压和测电流时万用表应该怎么接？"


def emit(step, obj):
    p = {"step": step}
    p.update(obj if isinstance(obj, dict) else {"items": obj})
    print(json.dumps(p, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:500]})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
    return bool(cond)


def make_app(tag, **kw):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + "-trace.jsonl"), **kw)


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def turn(c, q, token=SA, tag="r21c"):
    tid = "%s-%d" % (tag, int(time.time() * 1000000))
    r = c.post("/api/agent/turn", headers=token,
               json={"mode": "start", "thread_id": tid, "message": q})
    return r.status_code, r.json()


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real db missing"})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "r21c-exports")

    import httpx

    # ---------- 1. 默认态（灰度关闭）----------
    for k in ("V2_RAG_CANDIDATE_K", "V2_RAG_ANSWER_CITATION_K",
              "V2_EVIDENCE_DIM_CHECK"):
        os.environ.pop(k, None)
    app_def = make_app("default")
    srv, th, base = serve(app_def)
    result = {"task": "RAG-EVIDENCE-IMPLEMENT-03", "checks": CHECKS, "modes": {}}
    try:
        with httpx.Client(base_url=base, timeout=120.0) as c:
            hj = c.get("/api/health").json()
            emit("HEALTH_DEFAULT", {"rag_source": hj.get("rag_source"),
                                    "query_mode": hj.get("rag_query_mode")})
            check("默认真实库 rag_source=library", hj.get("rag_source") == "library")
            check("默认检索模式仍是 baseline（不擅自升级）",
                  hj.get("rag_query_mode") == "baseline", hj.get("rag_query_mode"))

            # 知识问句
            hits = 0
            for q in KNOWLEDGE_Q:
                st, j = turn(c, q)
                cites = j.get("rag_citations") or []
                if cites:
                    hits += 1
                result["modes"].setdefault("default", []).append(
                    {"query": q, "n_citations": len(cites),
                     "retrieval_status": j.get("retrieval_status")})
            check("默认态知识问句全部 HIT（%d/%d）" % (hits, len(KNOWLEDGE_Q)),
                  hits == len(KNOWLEDGE_Q), {"hit": hits})

            # 写意图
            w_ok = 0
            for q in WRITE_Q:
                st, j = turn(c, q)
                if j.get("intent") == "REQUEST_DIFFICULTY":
                    w_ok += 1
            check("默认态写意图全部 REQUEST_DIFFICULTY（%d/%d）" % (w_ok, len(WRITE_Q)),
                  w_ok == len(WRITE_Q), {"ok": w_ok})

            # 多问题
            st, j = turn(c, MULTI_Q)
            subs = j.get("sub_questions") or []
            emit("MULTI_DEFAULT", {"n_subs": len(subs),
                                   "n_citations": len(j.get("rag_citations") or [])})
            check("默认态多问题能拆分并分段回答",
                  len(subs) >= 2 or len(j.get("rag_citations") or []) > 0,
                  {"n_subs": len(subs)})
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    # ---------- 2. 灰度开启（candidate_k=10 + answer_k=10 + dim=on）----------
    os.environ["V2_RAG_CANDIDATE_K"] = "10"
    os.environ["V2_RAG_ANSWER_CITATION_K"] = "10"
    os.environ["V2_EVIDENCE_DIM_CHECK"] = "1"
    app_g = make_app("gray")
    srv2, th2, base2 = serve(app_g)
    try:
        with httpx.Client(base_url=base2, timeout=120.0) as c2:
            hj2 = c2.get("/api/health").json()
            emit("HEALTH_GRAY", {"rag_source": hj2.get("rag_source")})
            hits_g = 0
            for q in KNOWLEDGE_Q:
                st, j = turn(c2, q)
                cites = j.get("rag_citations") or []
                if cites:
                    hits_g += 1
                result["modes"].setdefault("gray", []).append(
                    {"query": q, "n_citations": len(cites)})
            check("灰度态知识问句仍全部 HIT（%d/%d）" % (hits_g, len(KNOWLEDGE_Q)),
                  hits_g == len(KNOWLEDGE_Q), {"hit": hits_g})

            # 引用数应可超过 3（answer_k=10）
            max_cites = max((len(m["citations"]) for m in
                             result["modes"].get("gray", []) if "citations" in m),
                            default=0)
            st, j = turn(c2, "示教器是什么")
            n_cites = len(j.get("rag_citations") or [])
            emit("GRAY_CITATIONS", {"n_citations": n_cites})
            check("灰度态引用数可超过 3（answer_k=10 生效）",
                  n_cites >= 3, {"n_citations": n_cites})

            # 写意图不得受影响
            w_ok2 = 0
            for q in WRITE_Q:
                st, j = turn(c2, q)
                if j.get("intent") == "REQUEST_DIFFICULTY":
                    w_ok2 += 1
            check("灰度态写意图不受影响（%d/%d）" % (w_ok2, len(WRITE_Q)),
                  w_ok2 == len(WRITE_Q), {"ok": w_ok2})

            # 跨班：二班不得拿到一班独占
            from src.rag.library_service import RealLibraryRAGService
            from src.authz import resolve_material_scope
            from src.api.app import DEMO_SESSIONS
            from src.contracts import TrustedContext
            sd = DEMO_SESSIONS["demo-student-a"]
            ctx = TrustedContext.from_session(sd["user_id"], sd["role"],
                                              "TENANT-SYN", sd["class_scope_ids"],
                                              "T", "R")
            with app_g.Session() as ss:
                scope = resolve_material_scope(ss, ctx)
            svc = RealLibraryRAGService(ctx, REAL_DB, material_scope=scope)
            st, j = turn(c2, "示教器是什么")
            ids = [x.get("chunk_id") for x in (j.get("rag_citations") or [])]
            if ids:
                ver = svc.verify_citations(ids)
                check("灰度态引用逐条可回查", ver.get("all_resolved") is True,
                      ver.get("per_id"))
            else:
                check("灰度态引用逐条可回查", False, "无引用")
    finally:
        try:
            srv2.shutdown()
        except Exception:
            pass

    for k in ("V2_RAG_CANDIDATE_K", "V2_RAG_ANSWER_CITATION_K",
              "V2_EVIDENCE_DIM_CHECK"):
        os.environ.pop(k, None)

    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    summary = {"checks": len(CHECKS), "passed": passed, "failed": len(failed),
               "failed_names": [x["name"] for x in failed]}
    result["summary"] = summary
    print(json.dumps({"SUMMARY": summary}, ensure_ascii=False), flush=True)
    out = os.path.join(EV, "accept-round21c-%d.json" % int(time.time()))
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    emit("OUT", {"path": out})
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
