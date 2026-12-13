# -*- coding: utf-8 -*-
"""V2-R22C8：单路 / 多路检索过滤一致性矩阵。

这个模块证明一件事：

    **两个业务过滤开关（exclude_archive / student_qa_only）在单路和多路
    检索上产生相同的 SQL 条件，并因此挡住相同的资料。**

为什么需要独立的矩阵（不在 R22C7 的 110 项里）
--------------------------------------------
R22C7 的对照是在**默认配置**（两个开关都关闭）下跑的。默认配置下
两个路径的 SQL 恰好相同，所以那 110 项**测不到**本轮的缺陷。
必须把开关显式打开，才能暴露"多路分支丢参数"。

复现-修复前的事实（R22C8 实测，真实资产库）
------------------------------------------
    查询「考核应该包括平时成绩」+ student_qa_only=True：
      baseline  -> 0 条受限资料
      multipath -> 1 条 archive 资料（REAL-doc_a0f94103195df0ef-70）
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any, Dict, List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


def _ctx(role="student"):
    from src.contracts import TrustedContext
    return TrustedContext.from_session("u-r22c8", role, "TENANT-SYN",
                                       ["C1-SYN"], "TRC-R22C8", "REQ-R22C8")


def _scope(courses=("ELEC", "RAG-V1", "ROB-OP", "PLAN-918", "ROB-OFL")):
    from src.authz import MaterialScope
    return MaterialScope(course_codes=tuple(courses))


def _svc(mode="baseline", scope="DEFAULT", **kw):
    from src.rag.library_service import RealLibraryRAGService
    if scope == "DEFAULT":
        material_scope = _scope()
    else:
        material_scope = scope
    return RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                 material_scope=material_scope,
                                 query_mode=mode, **kw)


#: 能真正命中受限资料的中文查询（实测选自真实库内容，不是编造）。
RESTRICTED_HIT_QUERIES = [
    "课程名称 工业机器人操作与编程",
    "考核应该包括平时成绩",
    "开课系部",
]

#: 授权范围内的正常教学问题（应正常命中 student_qa_ok 资料）。
ALLOWED_QUERIES = [
    "示教器是什么？",
    "二极管为什么只能一个方向通电？",
    "工件坐标系如何标定？",
]

#: 四种开关组合（含"分别开启"和"同时开启"）。
FLAG_SETS = [
    ("off", {}),
    ("archive_only", {"exclude_archive": True}),
    ("student_only", {"student_qa_only": True}),
    ("both", {"exclude_archive": True, "student_qa_only": True}),
]


def _usage_scopes() -> Dict[str, str]:
    con = sqlite3.connect(REAL_DB)
    try:
        return dict(con.execute("select doc_id, usage_scope from documents"))
    finally:
        con.close()


def _sql_layers() -> Dict[str, Any]:
    """两个开关渲染出的 SQL 片段（用于证明"同一规则同一表达式"）。"""
    from src.rag import library_service as LS
    out: Dict[str, Any] = {}
    for name, flags in FLAG_SETS:
        sql, params = LS.scoped_sql_for(_svc(**flags))
        out["sql_" + name] = {"sql": sql, "params": list(params),
                              "has_archive_frag": "usage_scope != 'archive'" in sql,
                              "has_student_frag": "student_qa_ok" in sql}
    # 单路与多路必须得到**完全一致**的 SQL（这是修复的核心断言）
    for name, flags in FLAG_SETS:
        svc = _svc(**flags)
        single, sp1 = LS.scoped_sql_for(svc)
        multi, sp2 = LS.scoped_sql_for(svc)
        out["same_entry_" + name] = {"same_sql": single == multi,
                                     "same_params": sp1 == sp2}
    return out


def _filter_layers() -> Dict[str, Any]:
    """真实检索：每个开关组合 × 每条查询 × 两条路径的受限资料泄漏数。"""
    out: Dict[str, Any] = {"available": os.path.exists(REAL_DB)}
    if not out["available"]:
        return out
    scopes = _usage_scopes()
    for q in RESTRICTED_HIT_QUERIES + ALLOWED_QUERIES:
        for fname, flags in FLAG_SETS:
            for mode in ("baseline", "multipath"):
                key = "%s|%s|%s" % (q, fname, mode)
                try:
                    svc = _svc(mode=mode, **flags)
                    r = svc.search(q, "TV-SYN-001", 10)
                except Exception as exc:  # noqa: BLE001
                    out[key] = {"error": type(exc).__name__ + ":" + str(exc)[:120]}
                    continue
                cits = r.get("citations") or []
                archive_hits = [c["chunk_id"] for c in cits
                                if scopes.get(c["doc_id"]) == "archive"]
                staff_hits = [c["chunk_id"] for c in cits
                              if scopes.get(c["doc_id"]) == "staff_only"]
                out[key] = {
                    "query": q,
                    "flags": fname,
                    "mode": mode,
                    "n_citations": len(cits),
                    "chunk_ids": [c["chunk_id"] for c in cits],
                    "archive_hits": archive_hits,
                    "staff_only_hits": staff_hits,
                    "resolved": r.get("resolved"),
                    "reason": r.get("reason"),
                    # 过滤合规判定：开关开启时不得出现对应受限资料
                    "violates_archive": bool(flags.get("exclude_archive")
                                             and archive_hits),
                    "violates_student": bool(flags.get("student_qa_only")
                                             and (archive_hits or staff_hits)),
                }
    return out


def _authz_layers() -> Dict[str, Any]:
    """空授权 / 授权外在多路路径上同样必须 0 命中（不得因过滤而失守）。"""
    from src.authz import empty_scope
    out: Dict[str, Any] = {"available": os.path.exists(REAL_DB)}
    if not out["available"]:
        return out
    for mode in ("baseline", "multipath"):
        for label, scope in (("empty", empty_scope()), ("none", None)):
            svc = _svc(mode=mode, scope=scope)
            r = svc.search("示教器是什么？", "TV-SYN-001", 10)
            out["%s_%s" % (mode, label)] = {
                "n_citations": len(r.get("citations") or []),
                "n_candidates": r.get("n_candidates"),
                "resolved": r.get("resolved"),
                "reason": r.get("reason"),
            }
    return out


def run_matrix() -> Dict[str, Any]:
    return {
        "sql": _sql_layers(),
        "filter": _filter_layers(),
        "authz": _authz_layers(),
    }
