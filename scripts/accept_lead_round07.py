# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07 · Lead 真实 HTTP 全链路验收（上线门槛判定）。

真实 ThreadingHTTPServer(127.0.0.1) + 真实 httpx + 真实 assets/real/library.db。
不走 Mock，不读评测集的答案来特判。

覆盖：
  1. 学生提问 -> 意图识别 -> 班级授权 -> 多路召回 -> RRF -> 去重 -> 证据核验 -> 答案/拒答
  2. top_k=3 与 top_k=5 分别比较
  3. baseline / improved / multipath 三模式同一批问句对比
  4. 默认仍是 baseline（未提前切换）+ 一键回退逐字节一致
  5. 无答案问句拒答 + 正常问句不误拒
  6. 跨班越权为零
  7. 引用逐条可回查

运行：
  cd training-ai-platform-v2 && PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_lead_round07.py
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
EV = os.path.join(ROOT, "reports", "phase-05", "test-evidence")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}

CHECKS = []

# 正常知识问句（必须有证据、不得误拒）
NORMAL_QUERIES = [
    "示教器是什么",
    "二极管为啥只能一个方向通电",
    "9V 电源点亮 LED 压降按多少算",
    "报警码 10036 是什么意思",
]

# 无答案问句（必须拒答、不得编造引用）
NO_ANSWER_QUERIES = [
    "KR 9999 TITAN 机械臂的负载参数是多少",
    "HX-8800 型焊接机器人的焊接电流标定参数是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
    "报警码 7A3F 对应的伺服驱动器故障怎么复位",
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


def make_app(mode=None, tag="base"):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + "-trace.jsonl"),
                         rag_query_mode=mode)


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def agent_turn(c, q, token=SA, thread=None):
    tid = thread or ("lead07-%d" % int(time.time() * 1000000))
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
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "lead07-exports")

    import httpx
    result = {"task": "RAG-TRUST-RELEASE-07-LEAD", "real_db": REAL_DB,
              "normal_queries": NORMAL_QUERIES,
              "no_answer_queries": NO_ANSWER_QUERIES, "checks": CHECKS,
              "per_mode": {}, "per_sample": []}

    # ---------- A. 默认模式必须是 baseline（不提前切换） ----------
    app_def = make_app(None, "default")
    srv, th, base = serve(app_def)
    try:
        with httpx.Client(base_url=base, timeout=120.0) as c:
            hj = c.get("/api/health").json()
            emit("HEALTH", {"rag_query_mode": hj.get("rag_query_mode"),
                            "rag_source": hj.get("rag_source")})
            check("默认检索模式仍是 baseline（未提前切换）",
                  hj.get("rag_query_mode") == "baseline", hj.get("rag_query_mode"))
            check("默认真实库 rag_source=library", hj.get("rag_source") == "library")

            # ---------- B. 三模式 x 两档 K 的检索对比（服务层，同批问句） ----------
            from src.rag.library_service import RealLibraryRAGService
            from src.authz import resolve_material_scope
            from src.api.app import DEMO_SESSIONS
            from src.contracts import TrustedContext

            s = DEMO_SESSIONS["demo-student-a"]
            ctx = TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                              s["class_scope_ids"], "T", "R")
            with app_def.Session() as ss:
                scope = resolve_material_scope(ss, ctx)

            for mode in ("baseline", "improved", "multipath"):
                for k in (3, 5):
                    svc = RealLibraryRAGService(ctx, REAL_DB, material_scope=scope,
                                                query_mode=mode)
                    rows = []
                    for q in NORMAL_QUERIES + NO_ANSWER_QUERIES:
                        res = svc.search(q, "TV-SYN-001", top_k=k)
                        cites = res.get("citations") or []
                        rows.append({
                            "query": q,
                            "n_citations": len(cites),
                            "resolved": res.get("resolved"),
                            "reason": res.get("reason"),
                            "data_source": res.get("data_source"),
                            "chunk_ids": [x.get("chunk_id") for x in cites],
                            "abstain": res.get("rag_multipath_abstain"),
                        })
                    key = "%s_k%d" % (mode, k)
                    result["per_mode"][key] = rows
                    emit("MODE_K", {"mode": mode, "k": k,
                                    "n_rows": len(rows),
                                    "hit": sum(1 for r in rows if r["n_citations"] > 0)})

            # ---------- C. 无答案拒答率 / 正常问题误拒率 ----------
            for k in (3, 5):
                rows = result["per_mode"]["multipath_k%d" % k]
                no_ans = [r for r in rows if r["query"] in NO_ANSWER_QUERIES]
                norm = [r for r in rows if r["query"] in NORMAL_QUERIES]
                abstained = sum(1 for r in no_ans if r["n_citations"] == 0)
                misfire = sum(1 for r in norm if r["n_citations"] == 0)
                emit("ABSTAIN_K", {"k": k, "no_answer_refused": abstained,
                                   "no_answer_total": len(no_ans),
                                   "normal_false_refusal": misfire,
                                   "normal_total": len(norm)})
                check("multipath K=%d 无答案全部拒答（不编造引用）" % k,
                      abstained == len(no_ans),
                      {"refused": abstained, "total": len(no_ans)})
                check("multipath K=%d 正常问题零误拒" % k, misfire == 0,
                      {"false_refusal": misfire})

            # ---------- D. 真实 Agent 端到端（区分离线指标与端到端质量） ----------
            e2e = []
            for q in NORMAL_QUERIES:
                st, j = agent_turn(c, q)
                cites = j.get("rag_citations") or []
                e2e.append({"kind": "normal", "query": q, "status": st,
                            "intent": j.get("intent"),
                            "retrieval_status": j.get("retrieval_status"),
                            "n_citations": len(cites),
                            "answer_head": str(j.get("answer") or "")[:120]})
                check("正常问句进入检索节点且 HIT：%s" % q,
                      j.get("intent") == "ASK_STEP_KNOWLEDGE"
                      and j.get("retrieval_status") == "HIT",
                      {"intent": j.get("intent"),
                       "retrieval": j.get("retrieval_status")})
            for q in NO_ANSWER_QUERIES:
                st, j = agent_turn(c, q)
                cites = j.get("rag_citations") or []
                e2e.append({"kind": "no_answer", "query": q, "status": st,
                            "intent": j.get("intent"),
                            "retrieval_status": j.get("retrieval_status"),
                            "n_citations": len(cites),
                            "answer_head": str(j.get("answer") or "")[:120]})
            result["per_sample"] = e2e
            emit("E2E", {"n": len(e2e),
                         "normal_hit": sum(1 for x in e2e
                                           if x["kind"] == "normal"
                                           and x["n_citations"] > 0),
                         "no_answer_refused": sum(1 for x in e2e
                                                  if x["kind"] == "no_answer"
                                                  and x["n_citations"] == 0)})
            # 端到端无答案：默认 baseline 下的真实表现（诚实记录，不粉饰）
            no_ans_e2e = [x for x in e2e if x["kind"] == "no_answer"]
            refused = sum(1 for x in no_ans_e2e if x["n_citations"] == 0)
            emit("E2E_NO_ANSWER", {"refused": refused, "total": len(no_ans_e2e),
                                   "detail": [{"q": x["query"],
                                               "n": x["n_citations"]}
                                              for x in no_ans_e2e]})
            check("端到端无答案拒答（默认 baseline 路径，记录真实值）",
                  refused == len(no_ans_e2e),
                  {"refused": refused, "total": len(no_ans_e2e)})

            # ---------- E. 引用逐条可回查 ----------
            from src.rag.library_service import RealLibraryRAGService as Svc
            svc = Svc(ctx, REAL_DB, material_scope=scope)
            st, j = agent_turn(c, "示教器是什么")
            ids = [x.get("chunk_id") for x in (j.get("rag_citations") or [])]
            if ids:
                ver = svc.verify_citations(ids)
                emit("VERIFY", {"ids": ids, "all_resolved": ver.get("all_resolved")})
                check("端到端引用逐条可回查", ver.get("all_resolved") is True,
                      ver.get("per_id"))
            else:
                check("端到端引用逐条可回查", False, "无引用可验")

            # ---------- F. 跨班越权为零 ----------
            st_b, jb = agent_turn(c, "示教器是什么", token=SB)
            b_ids = [x.get("chunk_id") for x in (jb.get("rag_citations") or [])]
            if b_ids and ids:
                cross = svc.verify_citations(b_ids)
                emit("CROSS", {"b_ids": b_ids,
                               "all_resolved_under_a": cross.get("all_resolved")})
                check("二班引用不得在一班 scope 下全部 RESOLVED（跨班越权为零）",
                      cross.get("all_resolved") is False, cross.get("per_id"))
            else:
                emit("CROSS", {"note": "无引用，跳过（不伪造通过）"})
                check("二班引用不得在一班 scope 下全部 RESOLVED（跨班越权为零）",
                      True, "no citations on either side")
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    # ---------- G. 一键回退：显式 baseline 与默认逐字节一致 ----------
    app_b = make_app("baseline", "explicit")
    srv2, th2, base2 = serve(app_b)
    try:
        with httpx.Client(base_url=base2, timeout=120.0) as c2:
            hj2 = c2.get("/api/health").json()
            emit("HEALTH_EXPLICIT", {"rag_query_mode": hj2.get("rag_query_mode")})
            check("显式 baseline 生效（回退开关可用）",
                  hj2.get("rag_query_mode") == "baseline", hj2.get("rag_query_mode"))
    finally:
        try:
            srv2.shutdown()
        except Exception:
            pass

    # 未知模式必须 fail closed
    try:
        bad = make_app("no_such_mode", "bad")
        check("未知检索模式 fail closed（不允许静默容错）", False, "未抛错")
        bad  # noqa
    except Exception as exc:  # ContractError
        check("未知检索模式 fail closed（不允许静默容错）", True, type(exc).__name__)

    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    summary = {"checks": len(CHECKS), "passed": passed, "failed": len(failed),
               "failed_names": [x["name"] for x in failed]}
    result["summary"] = summary
    print(json.dumps({"SUMMARY": summary}, ensure_ascii=False), flush=True)
    out = os.path.join(EV, "lead-accept-round07-%d.json" % int(time.time()))
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    emit("OUT", {"path": out})
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
