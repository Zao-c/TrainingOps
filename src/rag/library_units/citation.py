# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：引用生成与 chunk 回查（从 library_service.py 原样平移）。

两部分：
  * `build_citation` —— 把一行库记录投影成可回查的 citation（含 provenance）；
  * `lookup_chunk`   —— 按 `REAL-<doc_id>-<unit_index>` 回查一行，用于
    `verify_citations` 防止模型伪造来源。

**引用必须能指向真实来源**：chunk_id 由真实 doc_id/unit_index 拼成，
title/locator 由 provenance 模块生成，绝不编造。伪造 / 不存在 / 非 SAFE /
未授权根 的 chunk_id 一律判定为不可解析。

注意 `lookup_chunk` 在空授权时直接返回 None（不给存在性差异）：
越权者无法通过"404 还是 403"推断某个 chunk 是否存在。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, Optional

from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import _UNIT_KEY, scope_conditions
from src.library.provenance import conversion_title, provenance_from_row, unit_locator

def build_citation(svc, chunk_prefix, con: sqlite3.Connection, r: sqlite3.Row) -> Dict[str, Any]:
    doc_id = r["doc_id"]
    unit_index = int(r["unit_index"])
    asset_ids = [x[0] for x in con.execute(
        "select asset_id from occurrences o where o.doc_id=? and " + _UNIT_KEY + "=?",
        (doc_id, unit_index)).fetchall()]
    p = provenance_from_row(r, asset_ids)
    p["chunk_id"] = "%s%s-%s" % (chunk_prefix, doc_id, unit_index)
    p["title"] = conversion_title(p["rel_path"], p["heading"])
    p["locator"] = unit_locator(p["unit_kind"], unit_index)
    p["reason"] = "FTS5 BM25 · SAFE · %s" % p["source_type"]
    p["score"] = float(r["rank"]) if r["rank"] is not None else 0.0
    return p

# ------------------------------------------------------------------ #
def lookup_chunk(svc, chunk_prefix, con: sqlite3.Connection, chunk_id: str) -> Optional[sqlite3.Row]:
    """按 REAL-<doc_id>-<unit_index> 回查；material_scope 与 _SQL 用同一个片段。"""
    if not isinstance(chunk_id, str) or not chunk_id.startswith(chunk_prefix):
        return None
    if svc._scope_empty():
        # fail closed：越权/空授权一律当作「不存在」，不给存在性差异。
        return None
    body = chunk_id[len(chunk_prefix):]
    try:
        doc_id, unit = body.rsplit("-", 1)
        unit_index = int(unit)
    except (ValueError, TypeError):
        return None
    frag, scope_params = scope_conditions(svc.material_scope, "d")
    return con.execute(
        "select c.doc_id, c.unit_index, d.sensitive_status, d.extract_status,"
        " d.source_root, d.rel_path "
        "from contexts c join documents d on d.doc_id=c.doc_id "
        "where c.doc_id=? and c.unit_index=? "
        "  and d.sensitive_status='SAFE' and d.extract_status='indexed' "
        "  and d.source_root in (" + ",".join("?" for _ in AUTHORIZED_ROOTS) + ") "
        + frag,
        (doc_id, unit_index, *AUTHORIZED_ROOTS, *scope_params),
    ).fetchone()
