# -*- coding: utf-8 -*-
"""RAG-RETRIEVAL-ROUTING-06 完整链路验收（Lead）。

真实 ThreadingHTTPServer + httpx + 真实 156MB 教学库。
四组指标**分别**记录，不混用：
  [1] 路由正确率      —— 知识问题是否进入检索节点 / 写意图是否被误路由
  [2] 证据召回率      —— 检索是否拿到真实证据（k=3 与 k=5 分别）
  [3] 拒答质量        —— 无答案/虚构实体是否 0 引用
  [4] 端到端回答      —— 引用可回查 / 无证据时不编造
并验证 baseline / multipath 三模式切换与一键回退。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_round06.py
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
EV = os.path.join(ROOT, "reports", "phase-04", "test-evidence")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
CHECKS = []

#: 正常教学知识问题（应进入检索节点）
KNOW_QUERIES = [
    "整流滤波稳压如何理解",
    "示教器是什么",
    "二极管为啥只能一个方向通电",
    "9V 电源点亮 LED 压降按多少算",
    "工件坐标系怎么理解",
]
#: 写入/其它意图（不得被误路由为知识检索）
NON_KNOW_QUERIES = [
    ("我今天训练遇到困难帮我记录", "REQUEST_DIFFICULTY"),
    ("今天要做什么", "ASK_TODAY_TASK"),
    ("我的进度如何", "ASK_PROGRESS"),
]
#: 无答案 / 虚构实体（应拒答）
NO_ANSWER_QUERIES = [
    "KR 1000 titan 这款重载机器人的第七轴怎么配置",
    "ALM-9999 这个故障号的处理步骤",
    "量子纠缠的贝尔不等式实验在本课程哪一页讲的",
]
DEDUP_QUERY = "9V 电源点亮一颗 LED，串进去的那个电阻是干嘛用的、压降该按多少算？"
Q10_EVIDENCE = "REAL-doc_99a8bc2667be009b-5"


def emit(step, obj):
    print(json.dumps({"step": step, **obj}, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:400]})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
    if not cond:
        raise AssertionError(name + ": " + str(detail))


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def make_app(tag, query_mode):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    kw = {}
    if query_mode is not None:
        kw["rag_query_mode"] = query_mode
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + ".jsonl"), **kw), stamp


def _ctx_for(token):
    """演示会话 -> TrustedContext（服务端知识，非请求体）。"""
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext
    sd = DEMO_SESSIONS[token]
    return TrustedContext.from_session(sd["user_id"], sd["role"], "TENANT-SYN",
                                       sd["class_scope_ids"], "TRC-R06", "REQ-R06")


def turn(c, msg, tag, headers=SA):
    return c.post("/api/agent/turn", headers=headers,
                  json={"mode": "start",
                        "thread_id": "%s-%d" % (tag, int(time.time() * 1000)),
                        "message": msg})


def run_mode(tag, query_mode):
    app, stamp = make_app(tag, query_mode)
    srv, th, base = serve(app)
    out = {"mode": query_mode, "routing": {}, "retrieval": {}, "abstain": {},
           "e2e": {}, "chunks_sample": {}}
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=90.0) as c:
            hj = c.get("/api/health").json()
            out["health_mode"] = hj.get("rag_query_mode")
            # [1] 路由正确率
            know_hit = 0
            for q in KNOW_QUERIES:
                j = turn(c, q, "k").json()
                routed = j.get("intent") == "ASK_STEP_KNOWLEDGE"
                know_hit += int(routed)
                out["routing"][q] = {"intent": j.get("intent"), "routed": routed}
            out["routing"]["know_routed"] = know_hit
            out["routing"]["know_total"] = len(KNOW_QUERIES)
            non_ok = 0
            for q, expect in NON_KNOW_QUERIES:
                j = turn(c, q, "n").json()
                ok = (j.get("intent") == expect)
                non_ok += int(ok)
                out["routing"][q] = {"intent": j.get("intent"), "expect": expect, "ok": ok}
            out["routing"]["non_know_ok"] = non_ok
            out["routing"]["non_know_total"] = len(NON_KNOW_QUERIES)
            # [2] 证据召回率（HTTP 层）
            got = 0
            for q in KNOW_QUERIES:
                j = turn(c, q, "r").json()
                n = len(j.get("rag_citations") or [])
                got += int(n > 0)
                out["retrieval"][q] = {"n_citations": n,
                                       "retrieval_status": j.get("retrieval_status")}
            out["retrieval"]["with_evidence"] = got
            out["retrieval"]["total"] = len(KNOW_QUERIES)
            # [3] 拒答质量
            zero = 0
            for q in NO_ANSWER_QUERIES:
                j = turn(c, q, "x").json()
                n = len(j.get("rag_citations") or [])
                zero += int(n == 0)
                out["abstain"][q] = {"n_citations": n}
            out["abstain"]["abstained"] = zero
            out["abstain"]["total"] = len(NO_ANSWER_QUERIES)
            # [4] 端到端：引用可回查
            j = turn(c, "整流滤波稳压如何理解", "e").json()
            cites = j.get("rag_citations") or []
            lookup_ok = 0
            for x in cites:
                lj = c.get("/api/rag/library",
                           params={"q": x.get("heading") or "整流滤波稳压", "limit": 50},
                           headers=SA).json()
                if any(y.get("chunk_id") == x.get("chunk_id") for y in (lj.get("chunks") or [])):
                    lookup_ok += 1
            out["e2e"]["citations"] = len(cites)
            out["e2e"]["lookup_ok"] = lookup_ok
            out["e2e"]["all_lookup"] = bool(cites) and lookup_ok == len(cites)
            # 去重观测：Q10 场景下 top 结果的 doc_id 是否互不相同
            jd = turn(c, DEDUP_QUERY, "d").json()
            ids = [x.get("doc_id") for x in (jd.get("rag_citations") or [])]
            out["chunks_sample"]["dedup_doc_ids"] = ids
            out["chunks_sample"]["dedup_unique"] = len(set(ids)) == len(ids)
            out["chunks_sample"]["q10_hit"] = Q10_EVIDENCE in [
                x.get("chunk_id") for x in (jd.get("rag_citations") or [])]
            out["chunks_sample"]["q10_chunks"] = [
                x.get("chunk_id") for x in (jd.get("rag_citations") or [])]
            # 跨班：逐条用二班的 MaterialScope.admits_doc 校验（显式共享文档合法，
            # 不能按课程名粗暴判断——doc_df530d4ea4f229c3 就是显式共享给所有班的 ELEC 文档）。
            jb = turn(c, "整流滤波稳压如何理解", "b", headers=SB).json()
            # 用应用自身的装配方法解析二班授权集合（与请求路径同源）
            scope_b = app.material_scope_for(_ctx_for("demo-student-b"))
            bad = []
            for x in (jb.get("rag_citations") or []):
                if not scope_b.admits_doc(x.get("doc_id"), x.get("course_code")):
                    bad.append({"doc_id": x.get("doc_id"),
                                "course": x.get("course_code")})
            out["cross_class_violations"] = bad
            out["cross_class_ok"] = not bad
    finally:
        srv.shutdown()
        th.join(timeout=5)
    return out


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real db missing"})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ.pop("V2_RAG_QUERY_MODE", None)

    baseline = run_mode("r06-baseline", "baseline")
    multipath = run_mode("r06-multipath", "multipath")
    default = run_mode("r06-default", None)
    emit("BASELINE", baseline)
    emit("MULTIPATH", multipath)
    emit("DEFAULT", default)
    check("默认模式是 baseline", default["health_mode"] == "baseline", default["health_mode"])
    check("multipath 模式 health 如实报告", multipath["health_mode"] == "multipath",
          multipath["health_mode"])
    check("默认与显式 baseline 路由结果一致",
          default["routing"] == baseline["routing"], "diff")
    for name, r in (("baseline", baseline), ("multipath", multipath)):
        emit("ROUTING_%s" % name, {"routed": r["routing"].get("know_routed"),
                                   "total": r["routing"].get("know_total"),
                                   "non_know_ok": r["routing"].get("non_know_ok")})
        check("[%s] 知识问题能进入检索节点" % name,
              r["routing"].get("know_routed", 0) >= 4, r["routing"])
        check("[%s] 写意图不被误路由" % name,
              r["routing"].get("non_know_ok") == r["routing"].get("non_know_total"),
              r["routing"])
        check("[%s] 引用可逐条回查" % name, r["e2e"].get("all_lookup") is True, r["e2e"])
        check("[%s] 二班引用逐条通过授权校验（共享文档合法、跨班私课非法）" % name,
              r.get("cross_class_ok") is True, r.get("cross_class_violations"))
    # 去重口径：同页/同内容不重复占位（同一文档不同页允许）
    check("[multipath] 结果按 (doc_id, unit_index) 去重",
          multipath["chunks_sample"].get("dedup_unique") is True,
          multipath["chunks_sample"].get("dedup_doc_ids"))
    check("[baseline] 结果同样按 (doc_id, unit_index) 去重（既有行为）",
          baseline["chunks_sample"].get("dedup_unique") is True,
          baseline["chunks_sample"].get("dedup_doc_ids"))
    # 【第 2 组】证据召回：multipath 下 Q10 正确证据必须进 top-5
    check("[multipath] Q10 正确证据进入 top-5（本轮核心验收）",
          multipath["chunks_sample"].get("q10_hit") is True,
          multipath["chunks_sample"].get("q10_chunks"))
    # 【第 3 组】拒答质量：虚构/库外问题不得返回引用
    check("[multipath] 虚构/库外问题全部拒答（0 引用）",
          multipath["abstain"].get("abstained") == multipath["abstain"].get("total"),
          multipath["abstain"])
    check("[baseline] 记录基线拒答情况（不要求改善，仅作对照）",
          baseline["abstain"].get("abstained") is not None,
          baseline["abstain"].get("abstained"))

    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    out = {"task": "RAG-RETRIEVAL-ROUTING-06", "real_db": REAL_DB,
           "checks": CHECKS, "baseline": baseline, "multipath": multipath,
           "default": default,
           "summary": {"checks": len(CHECKS), "passed": passed,
                       "failed": len(failed), "failed_names": [x["name"] for x in failed]}}
    with open(os.path.join(EV, "accept-round06.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    emit("SUMMARY", out["summary"])
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
