# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：授权范围内的语料统计探针（从 library_service.py 原样平移）。

证据判据需要回答"这个词在**我能看到的资料**里出现过吗"。本模块用与检索
**同一组 SQL 条件**（SAFE + indexed + 已授权来源根 + material_scope 片段）
统计 DF 与片段总数——口径不另立，因此不会出现"检索查不到但判据说有"。

三条失败语义（很重要）
--------------------
* 返回 `0`   = 该 token 在授权范围内**一次都没出现**，这是"库里没有"的硬证据；
* 返回 `-1`  = **查询失败/未知**。判据会忽略它，因为"不知道"既不能证明有、
  也不能证明没有。把失败当成 0 会误拒真实问句；当成 >0 会放行库外概念。
* `corpus_units` 同理：它决定要不要启用依赖统计前提的"新词跨度"判据。

本模块只读，不发任何写语句，也不改授权条件。
"""
from __future__ import annotations

import sqlite3
from typing import Dict

from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions

def corpus_df(svc, con: sqlite3.Connection, token: str) -> int:
    """在**授权范围内**统计 token 的文档频率（DF），口径与检索 SQL 同源。

    与检索使用同一组条件：assets_fts MATCH + SAFE + indexed + 授权来源根
    + material_scope 片段（scope_conditions）。不另立授权口径，也不放宽。

    返回 0 表示「该 token 在本次授权范围内一次都没出现」——这是判定
    NO_AUTHORIZED_EVIDENCE 的硬证据（不是猜测）。
    """
    frag, scope_params = scope_conditions(svc.material_scope, "d")
    sql = ("select count(*) from assets_fts f "
           " join documents d on d.doc_id=f.doc_id "
           " join contexts c on c.doc_id=d.doc_id "
           "   and c.unit_index=f.unit_index "
           " where assets_fts match ? "
           "   and d.sensitive_status='SAFE' "
           "   and d.extract_status='indexed' "
           "   and d.source_root in (" +
           ",".join("?" for _ in AUTHORIZED_ROOTS) + ") " + frag)
    term = '"' + str(token).replace('"', '""') + '"'
    try:
        row = con.execute(sql, (term, *AUTHORIZED_ROOTS,
                                *scope_params)).fetchone()
    except sqlite3.Error:
        # 查询失败不得变成「放行」：返回 -1 表示未知，判据会忽略它
        # （只有明确的 0 才构成「库里没有」的证据）。
        return -1
    return int(row[0]) if row is not None else -1

def corpus_units(svc, con: sqlite3.Connection) -> int:
    """授权范围内的片段总数（用于判定判据是否具备统计前提）。

    与检索同源：SAFE + indexed + 授权来源根 + material_scope 片段。
    查询失败返回 -1（未知），调用方据此不启用依赖统计的判据。
    """
    frag, scope_params = scope_conditions(svc.material_scope, "d")
    sql = ("select count(*) from contexts c "
           " join documents d on d.doc_id=c.doc_id "
           " where d.sensitive_status='SAFE' "
           "   and d.extract_status='indexed' "
           "   and d.source_root in (" +
           ",".join("?" for _ in AUTHORIZED_ROOTS) + ") " + frag)
    try:
        row = con.execute(sql, (*AUTHORIZED_ROOTS, *scope_params)).fetchone()
    except sqlite3.Error:
        return -1
    return int(row[0]) if row is not None else -1

def evidence_df_probe(svc, con: sqlite3.Connection):
    """返回一个可传给 assess_evidence(corpus_df=...) 的授权范围 DF 探针。

    带缓存：同一次检索里同一个 token 只查一次库。
    """
    cache: Dict[str, int] = {}

    def probe(token: str) -> int:
        key = str(token)
        if key not in cache:
            cache[key] = corpus_df(svc, con, key)
        return cache[key]

    return probe
