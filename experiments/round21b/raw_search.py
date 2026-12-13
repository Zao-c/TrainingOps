# -*- coding: utf-8 -*-
"""裸检索（raw_search）：只做 FTS + 授权过滤，**不调用 assess_evidence**。

为什么必须这样做（Lead 指出的致命缺陷）
------------------------------------
src 的 RealLibraryRAGService.search() **内部已经调用 assess_evidence**：
判据一旦判拒答就把 citations 清空。实验脚本若直接用它，拿到的是**已被
判据处理过的空列表**，再对这个空列表调各变体判据 -> 永远 NO_CANDIDATES，
参数级判据与 novel-term 修复根本没机会生效（B 组与 C 组结果完全相同就是证据）。

本模块复用 src 的 SQL 模板与授权渲染（保证与生产同源），但只取回**原始候选**，
把判定权交给调用方。这样 BASE/A/A5/B/C 五组基于同一批原始候选，
唯一变量才是判据本身 —— 这才是真正的单变量实验。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List

from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions
from src.rag import retrieval as RET
from src.rag.library_service import _scoped_sql


def raw_search(db_path: str, scope, query: str, top_k: int = 3,
               query_fn=None) -> List[Dict[str, Any]]:
    """取回 top_k 条原始候选（未经任何证据判据过滤）。"""
    fn = query_fn or RET.baseline_fts_query
    expr, _tokens = fn(query)
    if not expr:
        return []
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        sql, scope_params = _scoped_sql(scope)
        params: List[Any] = [expr, *AUTHORIZED_ROOTS, *scope_params,
                             max(int(top_k) * 4, 20)]
        rows: List[Dict[str, Any]] = []
        seen = set()
        for r in con.execute(sql, params).fetchall():
            key = (r["doc_id"], r["unit_index"])
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "chunk_id": "REAL-%s-%d" % (r["doc_id"], r["unit_index"]),
                "doc_id": r["doc_id"],
                "unit_index": r["unit_index"],
                "heading": r["heading"] or "",
                "body_text": r["body_text"] or "",
                "title": (r["title"] if "title" in r.keys() else "") or "",
                "course_code": r["course_code"],
            })
            if len(rows) >= max(1, int(top_k)):
                break
        return rows
    finally:
        con.close()


def make_df_probe(db_path: str, scope=None):
    """corpus_df / corpus_units 探针，**必须带 material_scope**（与服务层同源）。

    为什么必须带 scope（Lead 定位的根因）：
    src 的 RealLibraryRAGService._corpus_df 在**授权范围内**统计 token 的文档频率：
      assets_fts MATCH + SAFE + indexed + 授权来源根 + scope_conditions 片段。
    若实验探针用全库统计，DF 会比授权范围更大，判据就会误以为「这个词在库里存在」
    从而放行；而真实服务按授权统计得 DF=0 -> 判 NOVEL_TERM -> 拒答。
    这会让 BASE 组复现不出真实服务的误答数（实测 24 vs 真实 22）。
    """
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    cache: Dict[str, int] = {}
    frag, scope_params = scope_conditions(scope, "d")
    roots_ph = ",".join("?" for _ in AUTHORIZED_ROOTS)
    df_sql = ("select count(*) from assets_fts f "
              " join documents d on d.doc_id=f.doc_id "
              " join contexts c on c.doc_id=d.doc_id "
              "   and c.unit_index=f.unit_index "
              " where assets_fts match ? "
              "   and d.sensitive_status='SAFE' "
              "   and d.extract_status='indexed' "
              "   and d.source_root in (" + roots_ph + ") " + frag)
    units_sql = ("select count(*) from contexts c "
                 " join documents d on d.doc_id=c.doc_id "
                 " where d.sensitive_status='SAFE' "
                 "   and d.extract_status='indexed' "
                 "   and d.source_root in (" + roots_ph + ") " + frag)

    def df(token: str) -> int:
        key = str(token)
        if key in cache:
            return cache[key]
        term = '"' + key.replace('"', '""') + '"'
        try:
            row = con.execute(df_sql, (term, *AUTHORIZED_ROOTS,
                                       *scope_params)).fetchone()
            v = int(row[0]) if row is not None else -1
        except sqlite3.Error:
            v = -1
        cache[key] = v
        return v

    def units() -> int:
        try:
            row = con.execute(units_sql, (*AUTHORIZED_ROOTS,
                                          *scope_params)).fetchone()
            return int(row[0]) if row is not None else -1
        except sqlite3.Error:
            return -1

    return df, units, con


def make_df_probes_by_scope(db_path: str, scopes: Dict[Any, Any]):
    """按 identity 分别构造探针（不同身份 scope 不同，不能共用缓存）。"""
    out = {}
    for key, scope in scopes.items():
        out[key] = make_df_probe(db_path, scope)
    return out
