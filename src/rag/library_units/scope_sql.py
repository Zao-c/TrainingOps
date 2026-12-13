# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：MaterialScope -> SQL 授权下推（从 library_service.py 原样平移）。

**本模块是全系统"谁能看到哪些资料"的最终落点。** 它不发查询、不判业务，
只做一件事：把一个 MaterialScope 渲染成一段 WHERE 片段，插进检索 SQL。

三条不可违反的语义（HARDEN-03 / R3）
----------------------------------
1. `scope is None`      -> `("and 0 ", [])`：**授权无法确定 = 什么都读不到**。
   历史上 None 曾被渲染成 `("", [])`（不过滤全库），那是被修掉的漏洞。
2. `scope.empty is True` -> `("and 0 ", [])`：同样 fail closed。
3. 只有**显式 internal 凭据**（离线维护工具，internal=True 且 empty=False）
   才渲染 `("", [])`（全库基线）。它只能靠**主动构造**那个值对象得到，
   绝不可能因为"忘了传参数"而出现。

为什么插装点是常量结构而不是 str.replace
--------------------------------------
replace 是 **fail-open** 的：一旦锚点失配，replace 静默返回原文，
空 scope 就退化成"不过滤全库"且没有任何报错。改成
`_SQL_HEAD + archive_frag + frag + _SQL_ORDER_ANCHOR` 之后，
注入点变成语法结构本身，失配不再可能。

`_SQL_HEAD` / `_SQL_ORDER_ANCHOR` 由调用方（library_service.py）传入，
因为它们必须留在那个文件里供 AST 静态审查解析（见该文件注释）。
"""
from __future__ import annotations

from typing import Optional

from src.library.search import scope_conditions

def scope_contract_version(scope) -> Optional[str]:
    """契约版本常量（纯观测，不参与放行判断）。"""
    if scope is None:
        return None
    v = getattr(scope, "contract_version", None)
    if isinstance(v, str) and v:
        return v
    try:
        from src.authz import MATERIAL_SCOPE_CONTRACT_VERSION
        return MATERIAL_SCOPE_CONTRACT_VERSION
    except Exception:  # pragma: no cover - authz 包缺失时仍然可跑（None 语义）
        return None


def scoped_sql(scope, exclude_archive: bool = False,
               student_qa_only: bool = False, *,
               sql_head: str, sql_order_anchor: str):
    """把 MaterialScope 渲染进 _SQL 本体。

    HARDEN-03：只有**显式 internal 凭据**才原样返回 _SQL（无过滤基线）；
    None / empty 现在渲染出 "and 0 "，因此同样走下面的插装分支而不是原样返回。

    插装点是常量结构（_SQL_HEAD + frag + _SQL_ORDER_ANCHOR），不是 str.replace：
    replace 在锚点失配时会静默返回原文，等于空 scope 悄悄放行全库。

    R3：判定完全委托给 scope_conditions()（它内部用严格 isinstance 校验），
    不在此处 getattr(scope, "internal")。伪造 internal=True 的对象渲染出
    "and 0 "，因此照样走插装分支、返回 0 命中，不会因改用「结果判定」而
    意外放行。
    """
    frag, params = scope_conditions(scope, "d")
    # Round 21-E / S2：业务用途隔离。默认关闭时**不插入任何 SQL 片段**，
    # 返回的语句与改造前逐字节一致（E-G18）。
    # is null 兜底：旧库未迁移 usage_scope 字段时 NULL 不会被误排除。
    archive_frag = (" and (d.usage_scope is null or d.usage_scope != 'archive') "
                    if exclude_archive else "")
    # ROUND-21E / E-G12：学生侧业务用途白名单。默认关闭时不插入任何片段，
    # 语句与改造前逐字节一致（E-G18）。开启后只放行 student_qa_ok；
    # NULL 兜底放行，兼容尚未迁移 usage_scope 字段的旧库。
    student_frag = (" and (d.usage_scope is null or d.usage_scope = 'student_qa_ok') "
                    if student_qa_only else "")
    archive_frag = archive_frag + student_frag
    if not frag:
        return sql_head + archive_frag + sql_order_anchor, []
    return sql_head + archive_frag + frag + sql_order_anchor, params


def scope_is_unfiltered(scope) -> bool:
    """R3: 全库基线只认 scope_conditions 的 ("", []) 渲染结果。

    不引入 internal_scope / InternalSystemScope / is_internal_scope 任何符号
    （H2 AST 扫描禁止它们出现在 src/rag 请求路径）；判定口径与 SQL 侧严格
    同源。伪造对象 -> scope_conditions 返回 "and 0 " -> False -> fail closed。
    """
    return scope_conditions(scope, "d") == ("", [])


def scope_empty(scope) -> bool:
    """本次检索是否必须直接返回 0 命中（fail closed）。

    HARDEN-03：None 现在**也算空**。只有显式 internal 凭据（离线维护工具，
    internal=True 且 empty=False）才被当作「不限制」，与 scope_conditions
    的渲染结果严格一致，避免 SQL 侧与短路判断分叉。
    """
    if scope is None:
        return True
    # R3: 与 scope_conditions 的渲染结果**严格同源**，不读伪造对象的
    # empty 属性。判定口径是「渲染出 and 0 == 空」：
    #   * None / empty / 伪造 internal 对象 -> ("and 0 ", [])  -> True（fail closed）
    #   * 正常 MaterialScope -> "and (d.course_code ... or d.doc_id ...)" -> False
    #   * 受控 internal 凭据 -> ("", []) -> False（全库基线）
    # 绝不能反过来要求「只有 ('', []) 才非空」：那会把所有正常班级授权
    # 判成空、真实 RAG 检索 0 命中（teammate-b 实测回归）。
    # 旧实现末尾的 getattr(scope, "empty", True) 会被伪造对象的 empty=False
    # 骗成放行（teammate-c 红阶段探针实测），因此改为同源渲染判定。
    return scope_conditions(scope, "d")[0] == "and 0 "


def authz_reason(scope) -> str:
    """人读的授权观测说明；只做证据，不参与放行。

    HARDEN-03：None 不再有「legacy 不过滤」这条描述——它现在就是 fail closed，
    文案必须如实这么说，否则观测面会误导运维以为本次检索放行了全库。
    """
    if scope is None:
        return ("material_scope is None (fail closed): no authorization was injected,"
                " so 0 hits rather than the whole library")
    if scope_is_unfiltered(scope) and not scope_empty(scope):
        return ("internal maintenance scope (explicit, offline only): %r"
                " -> whole-library read, never reachable from a request path"
                % str(getattr(scope, "reason", "")))
    if scope_empty(scope):
        return ("empty material scope (fail closed): 0 course / 0 doc / 0 shared grant"
                " visible to this ctx -> 0 hits, not allow-all")
    return ("material scope %s: %d course_code(s), %d doc grant(s), %d shared doc(s)"
            % (scope_contract_version(scope),
               len(getattr(scope, "course_codes", ()) or ()),
               len(getattr(scope, "doc_ids", ()) or ()),
               len(getattr(scope, "shared_doc_ids", ()) or ())))
