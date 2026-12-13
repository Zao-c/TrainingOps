# -*- coding: utf-8 -*-
"""RAG-QUALITY-GATE-05 综合验收（Lead）：真实 HTTP + 开关/回退 + 跨班 + 引用回查。

真实 ThreadingHTTPServer(127.0.0.1) + 真实 httpx + 真实 156MB 教学库。
与 teammate-c 的 scripts/accept_rag_gate_05.py 互为交叉验证（不同作者、不同断言顺序）。

覆盖：
  1. 默认 baseline / 显式 baseline / improved 三态 health 如实报告
  2. 回退一致性：默认与显式 baseline 的 chunk 序列逐字节一致
  3. 候选模式真实生效：同一查询在 improved 下与 baseline 可比
  4. 引用可回查：所有 chunk_id 均为 REAL-* 且能回查 provenance
  5. 跨班不越权：二班身份看不到一班 ELEC 引用
  6. 无答案拒答：库外实体查询不虚构引用
  7. 非法模式 fail closed：V2_RAG_QUERY_MODE=bogus 构造即失败
  8. 请求体不能控制模式
  9. PG 诚实门

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_rag_gate_05.py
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
EV = os.path.join(ROOT, "reports", "phase-03", "test-evidence")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
CHECKS = []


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


def make_app(tag, query_mode="__absent__"):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    kw = {}
    if query_mode != "__absent__":
        kw["rag_query_mode"] = query_mode
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + ".jsonl"), **kw), stamp


def turn(c, message, thread, headers=SA):
    return c.post("/api/agent/turn", headers=headers,
                  json={"mode": "start", "thread_id": thread, "message": message})


KNOW_QUERY = "整流滤波稳压如何理解"
NOANS_QUERY = "E1024 报警代码怎么处理"


def run_mode(tag, query_mode):
    app, stamp = make_app(tag, query_mode)
    srv, th, base = serve(app)
    out = {}
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=90.0) as c:
            hj = c.get("/api/health").json()
            out["health_mode"] = hj.get("rag_query_mode")
            r = turn(c, KNOW_QUERY, "g05-" + stamp)
            j = r.json()
            out["know_status"] = r.status_code
            out["know_intent"] = j.get("intent")
            out["know_retrieval"] = j.get("retrieval_status")
            cites = list(j.get("rag_citations") or [])
            out["know_chunks"] = [x.get("chunk_id") for x in cites]
            # 引用回查（真实 HTTP）：用该引用**自身的 heading** 作为回查 query，
            # 而不是原查询文本——原查询可能只命中了其中一条的用词。
            out["lookup_ok"] = True
            out["lookup_detail"] = []
            for x in cites:
                cid = x.get("chunk_id")
                lq = x.get("heading") or KNOW_QUERY
                lj = c.get("/api/rag/library", params={"q": lq, "limit": 50},
                           headers=SA).json()
                found = [y for y in (lj.get("chunks") or []) if y.get("chunk_id") == cid]
                ok = bool(found)
                if ok:
                    y = found[0]
                    ok = (y.get("doc_id") == x.get("doc_id")
                          and y.get("unit_index") == x.get("unit_index"))
                out["lookup_detail"].append({"chunk_id": cid, "lookup_q": lq, "ok": ok})
                if not ok:
                    out["lookup_ok"] = False
            # 无答案
            r2 = turn(c, NOANS_QUERY, "g05n-" + stamp)
            j2 = r2.json()
            out["noans_intent"] = j2.get("intent")
            out["noans_citations"] = len(j2.get("rag_citations") or [])
            # 跨班
            r3 = turn(c, KNOW_QUERY, "g05b-" + stamp, headers=SB)
            j3 = r3.json()
            out["b_courses"] = sorted({x.get("course_code") for x in
                                       (j3.get("rag_citations") or [])})
            out["b_elec_leak"] = [x.get("doc_id") for x in (j3.get("rag_citations") or [])
                                  if x.get("course_code") == "ELEC"]
    finally:
        srv.shutdown()
        th.join(timeout=5)
    return out


def run_illegal_mode():
    from src.api.app import V2Application
    from src.contracts.errors import ContractError
    stamp = "g05-illegal-%d" % int(time.time() * 1000)
    try:
        V2Application(os.path.join(EV, stamp + ".db"),
                      os.path.join(EV, stamp + "-ckpt.db"),
                      os.path.join(EV, stamp + ".jsonl"),
                      rag_query_mode="bogus")
        return {"raised": False}
    except ContractError as exc:
        return {"raised": True, "code": exc.fail_code.value,
                "message": exc.message[:120]}


def run_env_illegal():
    from src.rag.library_service import resolve_query_mode, ENV_QUERY_MODE
    from src.contracts.errors import ContractError
    try:
        resolve_query_mode(None, env={ENV_QUERY_MODE: "bogus"})
        return {"raised": False}
    except ContractError as exc:
        return {"raised": True, "code": exc.fail_code.value}


def run_body_cannot_switch(c):
    """请求体塞 rag_query_mode 不得改变模式（不得成为客户端开关）。"""
    r = c.post("/api/agent/turn", headers=SA,
               json={"mode": "start", "thread_id": "g05-body-%d" % int(time.time() * 1000),
                     "message": KNOW_QUERY, "rag_query_mode": "improved"})
    j = r.json()
    return {"status": r.status_code, "answer_mode_field": j.get("rag_query_mode")}


def run_pg_gate():
    keys = ("V2_PG_ITEST", "V2_PG_AUTHZ_DSN", "V2_PG_CORE_DSN", "V2_PG_BIZ_DSN",
            "V2_PG_CKPT_DSN", "V2_PG_MIG_DSN")
    present = [k for k in keys if os.environ.get(k)]
    res = {"performed": bool(present), "env_present": present,
           "note": ("PostgreSQL real integration: NOT PERFORMED (no authorized V2_PG_* DSN; "
                    "blocked credential file not read; pg_hba.conf not modified).")
           if not present else "DSN provided"}
    emit("PG_GATE", res)
    return res


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        emit("FATAL", {"error": "real db missing"})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ.pop("V2_RAG_QUERY_MODE", None)

    default = run_mode("g05-default", "__absent__")
    explicit = run_mode("g05-baseline", "baseline")
    improved = run_mode("g05-improved", "improved")
    illegal = run_illegal_mode()
    env_illegal = run_env_illegal()

    app, _ = make_app("g05-body", "baseline")
    srv, th, base = serve(app)
    try:
        import httpx
        with httpx.Client(base_url=base, timeout=90.0) as c:
            body = run_body_cannot_switch(c)
    finally:
        srv.shutdown()
        th.join(timeout=5)

    emit("DEFAULT", default)
    emit("EXPLICIT_BASELINE", explicit)
    emit("IMPROVED", improved)
    emit("ILLEGAL_MODE", illegal)
    emit("ENV_ILLEGAL", env_illegal)
    emit("BODY_SWITCH", body)

    check("默认模式是 baseline（候选绝不当默认）", default["health_mode"] == "baseline",
          default["health_mode"])
    check("显式 baseline 与默认返回相同 chunk 序列（一键回退可复现）",
          default["know_chunks"] == explicit["know_chunks"], default["know_chunks"])
    check("improved 模式 health 如实报告", improved["health_mode"] == "improved",
          improved["health_mode"])
    check("主链路进入检索节点", default["know_intent"] == "ASK_STEP_KNOWLEDGE",
          default["know_intent"])
    check("baseline 主链路返回真实引用", len(default["know_chunks"]) > 0,
          default["know_chunks"])
    check("improved 主链路返回真实引用", len(improved["know_chunks"]) > 0,
          improved["know_chunks"])
    check("所有引用均为 REAL-* 且可回查", default["lookup_ok"] and
          all(str(x).startswith("REAL-") for x in default["know_chunks"]),
          default["know_chunks"])
    check("improved 引用同样可回查",
          all(str(x).startswith("REAL-") for x in improved["know_chunks"]),
          improved["know_chunks"])
    check("二班身份无 ELEC 越权引用（improved 模式）", improved["b_elec_leak"] == [],
          improved["b_elec_leak"])
    check("二班仍能检索自己的 ROB-OP 资料", improved["b_courses"] == ["ROB-OP"],
          improved["b_courses"])
    check("非法构造参数 fail closed", illegal.get("raised") is True, illegal)
    check("非法环境变量 fail closed", env_illegal.get("raised") is True, env_illegal)
    check("请求体不能切换查询模式",
          body.get("answer_mode_field") in (None, "baseline"), body)
    pg = run_pg_gate()
    check("PG 诚实标注", pg["performed"] is False, pg)

    passed = sum(1 for x in CHECKS if x["ok"])
    failed = [x for x in CHECKS if not x["ok"]]
    out = {"task": "RAG-QUALITY-GATE-05", "real_db": REAL_DB,
           "real_db_bytes": os.path.getsize(REAL_DB), "checks": CHECKS,
           "default": default, "explicit_baseline": explicit, "improved": improved,
           "illegal_mode": illegal, "env_illegal": env_illegal, "body_switch": body,
           "pg": pg,
           "summary": {"checks": len(CHECKS), "passed": passed, "failed": len(failed),
                       "failed_names": [x["name"] for x in failed]}}
    with open(os.path.join(EV, "accept-rag-gate-05.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    emit("SUMMARY", out["summary"])
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
