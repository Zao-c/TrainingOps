# -*- coding: utf-8 -*-
"""R22C8 复现脚本：证明单路与多路检索的过滤参数不一致。

对比两个路径在同一开关组合下真正执行的 SQL：
  * 单路（search 的 else 分支）：_scoped_sql(scope, exclude_archive=..., student_qa_only=...)
  * 多路（_route_rows）：_scoped_sql(scope)  <- 两个开关被丢弃

并统计各自返回的 archive / staff_only 文档数，量化缺陷影响。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("V2_AUTH_MODE", "demo")

from src.rag import library_service as LS
from tests.r22c7_library_matrix import _ctx, _scope, REAL_DB


def scoped_sql_text(**kw):
    return LS._scoped_sql(_scope(), **kw)[0]


def show_sql_diff():
    single = scoped_sql_text(exclude_archive=True, student_qa_only=True)
    multi = scoped_sql_text()
    print("=== SQL 对比 ===")
    print("single has archive filter:", "usage_scope != 'archive'" in single)
    print("multi  has archive filter:", "usage_scope != 'archive'" in multi)
    print("single has student filter:", "student_qa_ok" in single)
    print("multi  has student filter:", "student_qa_ok" in multi)
    print("identical:", single == multi)


def scope_counts(kw):
    """按给定过滤条件统计授权范围内各 usage_scope 的片段数。"""
    import sqlite3
    from src.library.search import scope_conditions
    from src.library.authz import AUTHORIZED_ROOTS
    frag, params = scope_conditions(_scope(), "d")
    sql = ("select d.usage_scope, count(*) from contexts c "
           " join documents d on d.doc_id=c.doc_id "
           " where d.sensitive_status='SAFE' and d.extract_status='indexed' "
           "   and d.source_root in (" + ",".join("?" for _ in AUTHORIZED_ROOTS) + ") "
           "   and c.body_text is not null " + frag +
           " group by 1")
    con = sqlite3.connect(REAL_DB)
    try:
        rows = con.execute(sql, (*AUTHORIZED_ROOTS, *params)).fetchall()
    finally:
        con.close()
    return dict(rows)


def route_rows_scope_stats(con, expr, limit=200):
    """复刻 _route_rows 的 SQL（不带过滤开关），统计返回行的 usage_scope。"""
    sql, _ = LS._scoped_sql(_scope())
    from src.library.authz import AUTHORIZED_ROOTS
    from src.library.search import scope_conditions
    _, sp = scope_conditions(_scope(), "d")
    params = [expr, *AUTHORIZED_ROOTS, *sp, limit]
    out = {}
    for r in con.execute(sql, params).fetchall():
        sc = r["usage_scope"] if "usage_scope" in r.keys() else "?"
        out[sc] = out.get(sc, 0) + 1
    return out


def main():
    show_sql_diff()
    print()
    print("=== 授权范围内片段数（按 usage_scope） ===")
    print("  ", scope_counts({}))
    print()
    # 用真实查询看多路路径能捞到什么
    import sqlite3
    svc = LS.RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                   material_scope=_scope(),
                                   query_mode="multipath")
    con = svc._connect()
    try:
        from src.rag import retrieval as RET
        plan = RET.build_multipath_plan("课件是什么")
        for route in plan["routes"]:
            if not route["expr"]:
                continue
            stats = route_rows_scope_stats(con, route["expr"])
            print("  route", route["name"], "-> usage_scope 分布:", stats)
    finally:
        con.close()


if __name__ == "__main__":
    main()
