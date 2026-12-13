# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：知识库服务行为对照矩阵（唯一定义处）。

这个模块用**同一套场景**分别跑重构前 / 重构后的
`src.rag.library_service.RealLibraryRAGService`，把结果逐项记下来。

为什么与 R22C6 不同：这里的判据**更硬**
--------------------------------------
retrieval 是纯函数，比结果就够。本轮的放行/拒绝发生在 **SQL 授权下推**，
因此必须额外做**字符串级**断言：

    _scoped_sql(scope, ...) 生成的 SQL 片段必须**逐字符**相同

只比"结果相同"是不够的：一条放行了全库的 SQL，在小样本上可能恰好
返回相似结果；只有逐字符比对才能证明授权条件没有被悄悄放宽。

四层覆盖
--------
1) **SQL 层**（纯函数、字符串级）：_SQL / _SQL_HEAD / _scoped_sql 在各种
   scope 下的完整语句与参数列表。
2) **授权判定层**：_scope_empty / _scope_is_unfiltered / _authz_reason，
   覆盖 None / 空 scope / 正常班级 / 伪造 internal / 受控 internal。
3) **服务层**（真实库、只读）：学生与教师、授权内外、课程隔离、
   有结果/空结果、证据充足/不足、引用与定位、top_k 与排序。
4) **回查层**：verify_citations 对真实/伪造/未授权 chunk_id 的判定。

归一化口径
----------
几乎不归一：分数是确定性的，chunk_id 是稳定的真实值。
唯一不比较的是 sqlite 连接对象本身（不可序列化）。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


# ---------------------------------------------------------------------------
# 身份 / 授权范围构造
# ---------------------------------------------------------------------------
def _ctx(role="student", classes=("C1-SYN",), user="u-r22c7"):
    from src.contracts import TrustedContext
    return TrustedContext.from_session(user, role, "TENANT-SYN",
                                       list(classes), "TRC-R22C7", "REQ-R22C7")


def _scope(courses=("ELEC", "RAG-V1", "ROB-OP", "PLAN-918", "ROB-OFL"),
           docs=(), shared=()):
    from src.authz import MaterialScope
    return MaterialScope(course_codes=tuple(courses),
                         doc_ids=tuple(docs), shared_doc_ids=tuple(shared))


def _empty_scope():
    from src.authz import empty_scope
    return empty_scope()


_MISSING = object()


def _svc(ctx=None, scope=_MISSING, db_path=None, **kw):
    """构造服务；scope 不传 = 默认五课程；显式 scope=None = 伪造的"漏注入"场景。

    必须区分"没传"与"传 None"：material_scope=None 是验证 fail-closed 的关键
    输入（未注入授权必须 0 命中），用一个 None 默认值会把这两种情况混在一起，
    让那条断言永远测不到。
    """
    from src.rag.library_service import RealLibraryRAGService
    material_scope = _scope() if scope is _MISSING else scope
    return RealLibraryRAGService(
        ctx if ctx is not None else _ctx(),
        db_path=db_path or REAL_DB,
        material_scope=material_scope,
        **kw)


# ---------------------------------------------------------------------------
# 层 1：SQL 与授权渲染（字符串级）
# ---------------------------------------------------------------------------
def _sql_layer(LS) -> Dict[str, Any]:
    from src.authz import MaterialScope, empty_scope
    out: Dict[str, Any] = {}

    # 常量本体（AST 静态审查也依赖这两个名字）
    out["_SQL"] = LS._SQL
    out["_SQL_HEAD"] = LS._SQL_HEAD
    out["_SQL_ORDER_ANCHOR"] = LS._SQL_ORDER_ANCHOR
    out["CHUNK_PREFIX"] = LS.CHUNK_PREFIX
    out["assert_head"] = (LS._SQL_ORDER_ANCHOR not in LS._SQL_HEAD
                          and LS._SQL.endswith(LS._SQL_ORDER_ANCHOR))

    cases = {
        "none": None,
        "empty": empty_scope(),
        "one_course": MaterialScope(course_codes=("ELEC",)),
        "five_courses": _scope(),
        "doc_grant": MaterialScope(course_codes=(), doc_ids=("doc_x",)),
        "shared_doc": MaterialScope(course_codes=(),
                                    shared_doc_ids=("doc_y",)),
        "two_docs": MaterialScope(course_codes=("ELEC", "ROB-OP"),
                                  doc_ids=("d1", "d2")),
    }
    for name, sc in cases.items():
        sql, params = LS._scoped_sql(sc)
        out["scoped_" + name] = {"sql": sql, "params": list(params)}
        sql_a, params_a = LS._scoped_sql(sc, exclude_archive=True)
        out["scoped_archive_" + name] = {"sql": sql_a, "params": list(params_a)}
        sql_s, params_s = LS._scoped_sql(sc, student_qa_only=True)
        out["scoped_student_" + name] = {"sql": sql_s, "params": list(params_s)}
        sql_b, params_b = LS._scoped_sql(sc, exclude_archive=True,
                                         student_qa_only=True)
        out["scoped_both_" + name] = {"sql": sql_b, "params": list(params_b)}

    # scope_conditions 渲染与 _scope_is_unfiltered 判定必须同源
    for name, sc in cases.items():
        out["unfiltered_" + name] = LS._scope_is_unfiltered(sc)

    # 查询生成器选择
    out["query_fn"] = {m: getattr(LS._query_fn_for_mode(m), "__name__", "?")
                       for m in ("baseline", "improved", "multipath")}
    return out


# ---------------------------------------------------------------------------
# 层 2：授权判定与观测面
# ---------------------------------------------------------------------------
def _authz_layer(LS) -> Dict[str, Any]:
    from src.authz import MaterialScope, empty_scope
    out: Dict[str, Any] = {}
    cases = {
        "none": None,
        "empty": empty_scope(),
        "normal": _scope(),
        "one_course": MaterialScope(course_codes=("ELEC",)),
    }
    for name, sc in cases.items():
        svc = _svc(scope=sc)
        out["empty_" + name] = svc._scope_empty()
        out["reason_" + name] = svc._authz_reason()
    # 伪造 internal 对象：必须 fail closed
    class Forged:
        empty = False
        internal = True
        course_codes = ()
        doc_ids = ()
        shared_doc_ids = ()
    svc_f = _svc(scope=Forged())
    out["empty_forged_internal"] = svc_f._scope_empty()
    out["reason_forged_internal"] = svc_f._authz_reason()
    # 受控 internal 凭据：全库基线
    from src.authz.internal import internal_scope
    svc_i = _svc(scope=internal_scope("offline-maintenance:r22c7"))
    out["empty_controlled_internal"] = svc_i._scope_empty()
    out["unfiltered_controlled_internal"] = LS._scope_is_unfiltered(
        internal_scope("offline-maintenance:r22c7"))
    return out


# ---------------------------------------------------------------------------
# 层 3：真实库检索（学生/教师、授权内外、课程隔离、证据、引用）
# ---------------------------------------------------------------------------
#: (标签, 查询, top_k, 身份, 课程范围, 额外构造参数)
CASES = [
    # 普通问题 / 专业术语 / 中文关键词
    ("student_normal", "示教器是什么？", 3, "student", None, {}),
    ("student_term", "二极管为什么只能一个方向通电？", 3, "student", None, {}),
    ("student_cjk", "限流电阻", 3, "student", None, {}),
    ("student_multi", "二极管 限流电阻 9V 电源", 3, "student", None, {}),
    # 教师访问同一批资料
    ("teacher_normal", "示教器是什么？", 3, "teacher", None, {}),
    ("teacher_term", "工件坐标系如何标定？", 3, "teacher", None, {}),
    # 授权内 vs 授权外（课程隔离）
    ("scope_elec_only", "示教器是什么？", 5, "student", ("ELEC",), {}),
    ("scope_robop_only", "示教器是什么？", 5, "student", ("ROB-OP",), {}),
    ("scope_all", "示教器是什么？", 5, "student", None, {}),
    ("scope_empty", "示教器是什么？", 5, "student", "EMPTY", {}),
    ("scope_none", "示教器是什么？", 5, "student", "NONE", {}),
    # 空结果 / 证据不足
    ("no_match", "量子纠缠焊接机的脉冲频率是多少", 3, "student", None, {}),
    ("no_match2", "液氮杜瓦瓶的真空度低于多少要返厂检漏", 3, "student", None, {}),
    ("fabricated", "XYZ-9999 报警 E999 怎么处理", 3, "student", None, {}),
    # top_k 与排序
    ("topk_3", "整流转稳压电路的作用是什么？", 3, "student", None, {}),
    ("topk_5", "整流转稳压电路的作用是什么？", 5, "student", None, {}),
    ("topk_10", "整流转稳压电路的作用是什么？", 10, "student", None, {}),
    # 引用与定位
    ("citation_locator", "工件坐标系如何标定？", 3, "student", None, {}),
    # multipath
    ("mp_normal", "示教器是什么？", 3, "student", None, {"query_mode": "multipath"}),
    ("mp_no_match", "量子纠缠焊接机的脉冲频率是多少", 3, "student", None,
     {"query_mode": "multipath"}),
    # improved 模式
    ("improved_normal", "示教器是什么？", 3, "student", None,
     {"query_mode": "improved"}),
    # 引用数配置
    ("answer_k_4", "示教器是什么？", 5, "student", None,
     {"answer_citation_k": 4}),
]


def _citation_view(c: Dict[str, Any]) -> Dict[str, Any]:
    """引用/来源信息的可回查面（逐字段）。"""
    keys = ("chunk_id", "doc_id", "unit_index", "title", "locator",
            "course_code", "course_name", "source_root", "rel_path",
            "source_type", "is_converted_copy", "unit_kind", "section",
            "page_index", "slide_index", "paragraph_index", "score",
            "reason", "sensitive_status", "extract_status",
            "merged_from_count", "fusion_score", "exact_match",
            "equivalent_doc_ids", "retrieval_routes")
    return {k: c.get(k) for k in keys if k in c}


def _resolve_scope(spec):
    if spec is None:
        return _scope()
    if spec == "NONE":
        return None
    if spec == "EMPTY":
        return _empty_scope()
    return _scope(courses=spec)


def _search_layer(LS) -> Dict[str, Any]:
    out: Dict[str, Any] = {"available": os.path.exists(REAL_DB)}
    if not out["available"]:
        return out
    for label, query, k, role, scope_spec, kw in CASES:
        ctx = _ctx(role=role)
        sc = _resolve_scope(scope_spec)
        kw2 = dict(kw)
        # D6 闸门：真实库 + 课次绑定问答需要发布记录；合成课次走兼容语义。
        kw2.setdefault("require_published_task", False)
        try:
            svc = _svc(ctx=ctx, scope=sc, **kw2)
            r = svc.search(query, "TV-SYN-001", k)
        except Exception as exc:  # noqa: BLE001
            out[label] = {"error": type(exc).__name__ + ":" + str(exc)}
            continue
        out[label] = {
            "query": r.get("query"),
            "resolved": r.get("resolved"),
            "reason": r.get("reason"),
            "data_source": r.get("data_source"),
            "n_candidates": r.get("n_candidates"),
            "n_citations": r.get("n_citations"),
            "candidate_ids": list(r.get("candidate_ids") or []),
            "candidate_k": r.get("candidate_k"),
            "answer_citation_k": r.get("answer_citation_k"),
            "rag_query_mode": r.get("rag_query_mode"),
            "authz_enforced": r.get("authz_enforced"),
            "authz_reason": r.get("authz_reason"),
            "authz_contract_version": r.get("authz_contract_version"),
            "authz_scope": r.get("authz_scope"),
            "rag_publish_check": r.get("rag_publish_check"),
            "rag_require_published_task": r.get("rag_require_published_task"),
            "rag_multipath": r.get("rag_multipath"),
            "rag_fusion": r.get("rag_fusion"),
            "mp_abstain": r.get("rag_multipath_abstain"),
            "mp_dedupe": r.get("rag_multipath_dedupe"),
            "citations": [_citation_view(c) for c in (r.get("citations") or [])],
            "provenance_n": len(r.get("rag_provenance") or []),
        }
    return out


# ---------------------------------------------------------------------------
# 层 4：引用回查（真实 / 伪造 / 未授权）
# ---------------------------------------------------------------------------
def _verify_layer(LS) -> Dict[str, Any]:
    out: Dict[str, Any] = {"available": os.path.exists(REAL_DB)}
    if not out["available"]:
        return out
    svc = _svc()
    real = svc.search("示教器是什么？", "TV-SYN-001", 3)
    real_ids = [c["chunk_id"] for c in (real.get("citations") or [])]
    out["real_ids_count"] = len(real_ids)
    if real_ids:
        out["verify_real"] = svc.verify_citations(real_ids)
        # 混入一个伪造 id：必须 NOT_FOUND_FABRICATED
        out["verify_mixed"] = svc.verify_citations(
            real_ids + ["REAL-fake-doc-9999"])
    out["verify_fake"] = svc.verify_citations(["REAL-fake-doc-1"])
    out["verify_garbage"] = svc.verify_citations(["not-a-chunk-id"])
    out["verify_bad_format"] = svc.verify_citations(["REAL-nodash"])
    out["verify_empty"] = svc.verify_citations([])
    # 空授权下：同一批真实 id 也必须判 NOT_FOUND（不给存在性差异）
    svc_empty = _svc(scope=_empty_scope())
    if real_ids:
        out["verify_empty_scope"] = svc_empty.verify_citations(real_ids[:3])
    return out


# ---------------------------------------------------------------------------
# 层 5：参数边界与默认配置
# ---------------------------------------------------------------------------
def _config_layer(LS) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    # 默认值
    for name in ("DEFAULT_QUERY_MODE", "VALID_QUERY_MODES",
                 "DEFAULT_CANDIDATE_K", "VALID_CANDIDATE_KS",
                 "DEFAULT_ANSWER_CITATION_K", "VALID_ANSWER_CITATION_KS",
                 "DEFAULT_EXCLUDE_ARCHIVE", "DEFAULT_STUDENT_QA_ONLY",
                 "DEFAULT_REQUIRE_PUBLISHED_TASK", "ENV_QUERY_MODE",
                 "ENV_CANDIDATE_K", "ENV_ANSWER_CITATION_K",
                 "ENV_EXCLUDE_ARCHIVE", "ENV_STUDENT_QA_ONLY",
                 "ENV_REQUIRE_PUBLISHED_TASK", "ANSWER_CITATION_K",
                 "DEFAULT_DB", "REPO_ROOT"):
        if hasattr(LS, name):
            v = getattr(LS, name)
            out[name] = list(v) if isinstance(v, (tuple, list)) else v
    # 解析函数：合法与非法输入
    probes = [
        ("query_mode", LS.resolve_query_mode, [None, "baseline", "improved",
                                              "multipath", "", "bogus", "improved "]),
        ("candidate_k", LS.resolve_candidate_k, [None, 3, 5, 10, "3", "abc",
                                                 "", "10 ", "7", 0, -1]),
        ("answer_citation_k", LS.resolve_answer_citation_k,
         [None, 3, 4, 5, 10, "3", "abc", "", "4 ", "7"]),
        ("require_published_task", LS.resolve_require_published_task,
         [None, True, False, "1", "0", "true", "no", "maybe", ""]),
        ("exclude_archive", LS.resolve_exclude_archive,
         [None, True, False, "1", "0", "yes", "off", "maybe", " 1"]),
        ("student_qa_only", LS.resolve_student_qa_only,
         [None, True, False, "1", "0", "yes", "off", "maybe", " 1"]),
    ]
    for name, fn, inputs in probes:
        rec = []
        for v in inputs:
            try:
                rec.append({"in": repr(v), "out": fn(v, env={})})
            except Exception as exc:  # noqa: BLE001
                rec.append({"in": repr(v),
                            "error": type(exc).__name__ + ":" + str(exc)[:160]})
        out["resolve_" + name] = rec
    # 环境变量路径
    out["env_overrides"] = {
        "query_mode": LS.resolve_query_mode(env={"V2_RAG_QUERY_MODE": "multipath"}),
        "candidate_k": LS.resolve_candidate_k(env={"V2_RAG_CANDIDATE_K": "5"}),
        "answer_k": LS.resolve_answer_citation_k(
            env={"V2_RAG_ANSWER_CITATION_K": "4"}),
    }
    return out


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def run_matrix(module=None) -> Dict[str, Any]:
    """跑完整矩阵。module 缺省时用当前 src.rag.library_service。"""
    LS = module
    if LS is None:
        from src.rag import library_service as LS  # noqa: N813
    return {
        "sql": _sql_layer(LS),
        "authz": _authz_layer(LS),
        "search": _search_layer(LS),
        "verify": _verify_layer(LS),
        "config": _config_layer(LS),
    }
