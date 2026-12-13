"""评测执行器：加载数据集 -> 走真实 RAG 服务检索 -> 输出结构与失败案例。

检索口径（等价性声明，供 Lead / C 复核）
----------------------------------------
真实 Agent 主图链路是 src/api/app.py::_agent_turn -> build_rag_service ->
RealLibraryRAGService(ctx, db_path, material_scope=material_scope_for(ctx)) ->
search(query, task_version_id, top_k)。本 runner 直接实例化同一个
RealLibraryRAGService，用同一个真实库、同一 MaterialScope 构造口径，调同一个
.search()；唯一变量是 FTS5 MATCH 表达式的生成函数：

  * baseline : 原样使用 src.library.search._fts_query（OR-of-bigrams）；
  * improved : 用 src.rag.retrieval.build_fts_query() 生成可解释查询表达式。

实现方式：RealLibraryRAGService 模块顶部从 src.library.search 导入
_fts_query，所以我们在本次评测进程内把
src.rag.library_service._fts_query 临时替换为所选生成器，结束后恢复。
这不改任何磁盘文件、不改主图、不改 A 拥有的实现；检索 SQL、SAFE 过滤、
授权下推、bm25 排序、provenance 回查全部仍是真实服务本体。
（另一种等价做法是把表达式注入 query，但那会改变 query 文本与
score/ranking 的可比性，故不采用。）

授权口径：直接读 assets/real/library.db 的 course_grants / material_grants /
material_shares 三张真实授权表构造 MaterialScope（与 resolve_material_scope
完全同源），并按 class_scope_ids 选择 TrustedContext。这样
cross_course_error_citations 能以 course_code 为准做硬判定。
"""
from __future__ import annotations

import inspect
import json
import os
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import metrics

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
DEFAULT_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")
DEFAULT_GOLDEN = os.path.join(REPO_ROOT, "evaluations", "phase-02",
                              "rag_quality_golden.jsonl")

CHUNK_PREFIX = "REAL-"


# ---------------------------------------------------------------------------
# 数据集
# ---------------------------------------------------------------------------
def load_dataset(path: str = DEFAULT_GOLDEN) -> List[Dict[str, Any]]:
    """加载 JSONL 评测集并做结构校验（失败即报错，绝不静默跳过坏样本）。"""
    samples: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            s = json.loads(line)
            for key in ("id", "query", "course_code", "identity",
                        "expected_evidence", "relevance", "provenance_note",
                        "split"):
                if key not in s:
                    raise ValueError("%s:%d missing field %s" % (path, lineno, key))
            if s["relevance"] not in metrics.VALID_RELEVANCE:
                raise ValueError("%s:%d bad relevance %r"
                                 % (path, lineno, s["relevance"]))
            if s["relevance"] == metrics.POSITIVE and not s["expected_evidence"]:
                raise ValueError("%s:%d positive sample has no evidence"
                                 % (path, lineno))
            if s["relevance"] in metrics.NO_ANSWER_LABELS and s["expected_evidence"]:
                raise ValueError("%s:%d no-answer sample must have empty evidence"
                                 % (path, lineno))
            for cid in s["expected_evidence"]:
                if not str(cid).startswith(CHUNK_PREFIX):
                    raise ValueError("%s:%d bad chunk_id %r"
                                     % (path, lineno, cid))
            samples.append(s)
    ids = [s["id"] for s in samples]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate sample ids in " + path)
    return samples


# ---------------------------------------------------------------------------
# 真实授权（只读库里的授权表，不读 .env / 不读凭据文件）
# ---------------------------------------------------------------------------
def read_grants(db_path: str) -> Dict[str, Dict[str, List[str]]]:
    """从真实库三张授权表读出每个 class_id 的 course / doc / shared 集合。

    与 src.authz.scope.resolve_material_scope 同源：course_grants(class_id)、
    material_grants(class_id)、material_shares(scope='all_classes')。
    """
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        by_class: Dict[str, Dict[str, List[str]]] = {}
        for r in con.execute(
                "select class_id, course_code from course_grants order by id"):
            by_class.setdefault(str(r["class_id"]),
                                {"course_codes": [], "doc_ids": [],
                                 "shared_doc_ids": []})
            by_class[str(r["class_id"])]["course_codes"].append(
                str(r["course_code"]))
        for r in con.execute(
                "select class_id, doc_id from material_grants order by id"):
            by_class.setdefault(str(r["class_id"]),
                                {"course_codes": [], "doc_ids": [],
                                 "shared_doc_ids": []})
            by_class[str(r["class_id"])]["doc_ids"].append(str(r["doc_id"]))
        shared = [str(r["doc_id"]) for r in con.execute(
            "select doc_id from material_shares where scope='all_classes'"
            " order by id")]
    finally:
        con.close()
    for v in by_class.values():
        v["shared_doc_ids"] = list(shared)
    return by_class


def _course_codes_for_docs(db_path: str, doc_ids: Sequence[str]) -> List[str]:
    if not doc_ids:
        return []
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    try:
        qs = ",".join("?" for _ in doc_ids)
        return [str(r[0]) for r in con.execute(
            "select distinct course_code from documents where doc_id in (%s)"
            % qs, list(doc_ids))]
    finally:
        con.close()


def allowed_courses_for(grants: Dict[str, Dict[str, List[str]]],
                        classes: Sequence[str], db_path: str) -> List[str]:
    """某身份可见的全部 course_code（含共享文档所属课程），用于跨课程判定。

    注意：这是「可见课程集合」而非「样本声明课程」。检索服务本身的 SQL
    授权过滤不放宽任何东西；这里只是给 metrics 一个独立判定基准。
    """
    out: List[str] = []
    for cl in classes:
        for cc in grants.get(str(cl), {}).get("course_codes", []):
            if cc not in out:
                out.append(cc)
        docs = list(grants.get(str(cl), {}).get("doc_ids", []))
        for cc in _course_codes_for_docs(db_path, docs):
            if cc not in out:
                out.append(cc)
    shared: List[str] = []
    for v in grants.values():
        shared = v.get("shared_doc_ids", [])
        break
    for cc in _course_codes_for_docs(db_path, shared):
        if cc not in out:
            out.append(cc)
    return out


def build_scope(grants: Dict[str, Dict[str, List[str]]],
                classes: Sequence[str]):
    """按真实授权表构造 MaterialScope（不自行放宽、不注入客户端参数）。"""
    from src.authz import MaterialScope
    courses: List[str] = []
    docs: List[str] = []
    shared: List[str] = []
    for cl in classes:
        g = grants.get(str(cl))
        if g is None:
            continue
        for x in g["course_codes"]:
            if x not in courses:
                courses.append(x)
        for x in g["doc_ids"]:
            if x not in docs:
                docs.append(x)
        shared = list(g["shared_doc_ids"])
    return MaterialScope(class_ids=tuple(str(c) for c in classes),
                         course_codes=tuple(courses), doc_ids=tuple(docs),
                         shared_doc_ids=tuple(shared))


def build_service(classes: Sequence[str], scope, db_path: str,
                  query_mode: Optional[str] = None):
    """构造与 HTTP 链路同款的 TrustedContext + RealLibraryRAGService。

    RAG-QUALITY-GATE-05：服务的查询处理模式现在由构造参数 query_mode 选择
    （服务端配置，默认 baseline）。评测必须**显式**传该参数，否则会被进程
    环境变量 V2_RAG_QUERY_MODE 悄悄改变口径 —— 那样 A/B 就不再同口径。
    对尚未支持该参数的历史版本，回退到「不传」（等价 baseline 行为）。
    """
    from src.contracts import Role, TrustedContext
    from src.rag.library_service import RealLibraryRAGService
    import inspect
    ctx = TrustedContext.from_session(
        "eval-probe", Role.STUDENT, "T-SYN", classes,
        "eval-trace-rag-quality", "eval-request-rag-quality")
    supported = "query_mode" in inspect.signature(
        RealLibraryRAGService.__init__).parameters
    if supported:
        return RealLibraryRAGService(ctx, db_path=db_path,
                                     material_scope=scope,
                                     query_mode=query_mode or "baseline")
    return RealLibraryRAGService(ctx, db_path=db_path, material_scope=scope)


# ---------------------------------------------------------------------------
# 模式：baseline / improved
# ---------------------------------------------------------------------------
def _baseline_query_fn():
    """原样返回 src.library.search._fts_query（OR-of-bigrams）。"""
    from src.library.search import _fts_query
    return _fts_query


def _improved_query_fn():
    from src.rag import retrieval
    return retrieval.build_fts_query


def resolve_query_fn(mode: str) -> Callable[[str], Any]:
    """返回 (query)->(fts_expr, tokens) 的生成函数。

    baseline 与 improved 都返回与 _fts_query 相同的二元组形状，保证
    RealLibraryRAGService.search() 里 expr, _ = _fts_query(...) 不变。
    """
    if mode == "baseline":
        return _baseline_query_fn()
    if mode in ("improved", "candidate"):
        return _improved_query_fn()
    raise ValueError("mode must be baseline|improved, got %r" % mode)


def normalize_mode(mode: str) -> str:
    """把 --mode candidate 归一到服务端的 improved 取值（对外叫法可不同）。"""
    value = str(mode or "").strip().lower()
    if value == "candidate":
        return "improved"
    if value not in ("baseline", "improved"):
        raise ValueError("mode must be baseline|candidate|improved, got %r" % (mode,))
    return value


def _cite_view(c: Dict[str, Any]) -> Dict[str, Any]:
    """报告里保留逐条回查所需字段，不外发正文以外的任何东西。"""
    return {
        "chunk_id": c.get("chunk_id"),
        "course_code": c.get("course_code"),
        "source_root": c.get("source_root"),
        "rel_path": c.get("rel_path"),
        "unit_index": c.get("unit_index"),
        "unit_kind": c.get("unit_kind"),
        "heading": (c.get("heading") or "")[:120],
        "section": (c.get("section") or "")[:80],
        "snippet": (c.get("snippet") or "")[:200],
        "score": c.get("score"),
        "sensitive_status": c.get("sensitive_status"),
        "extract_status": c.get("extract_status"),
    }


def run_evaluation(mode: str, *, k: int = 5,
                   db_path: str = DEFAULT_DB,
                   golden_path: str = DEFAULT_GOLDEN,
                   samples: Optional[Sequence[Dict[str, Any]]] = None,
                   query_fn: Optional[Callable[[str], Any]] = None
                   ) -> Dict[str, Any]:
    """跑一次完整评测，返回结构与失败案例（纯返回，不写文件）。

    可重复执行：同一 mode + 同一数据集 + 同一库 => 相同 citations 顺序。
    latency_ms 由 time.perf_counter 实测整次 service.search() 调用。
    """
    import src.rag.library_service as libsvc

    if not os.path.exists(db_path):
        raise FileNotFoundError("real library db not found: " + db_path)
    data = list(samples) if samples is not None else load_dataset(golden_path)
    grants = read_grants(db_path)
    service_mode = normalize_mode(mode)
    qfn = query_fn if query_fn is not None else resolve_query_fn(service_mode)

    # 口径说明（RAG-QUALITY-GATE-05）：
    # 现代服务（query_mode 构造参数）-> 用**显式参数**选模式，不受进程环境变量
    # V2_RAG_QUERY_MODE 影响；这是 A/B 同口径的前提。
    # 历史服务（无该参数）-> 保留原有的模块级 _fts_query 临时替换。
    original = libsvc._fts_query
    explicit_mode = "query_mode" in inspect.signature(
        libsvc.RealLibraryRAGService.__init__).parameters
    if not explicit_mode:
        libsvc._fts_query = qfn      # 历史回退路径；不落盘、不改 A 的文件
    per_sample: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []
    try:
        for s in data:
            classes = [str(x) for x in s["identity"]]
            scope = build_scope(grants, classes)
            allowed = allowed_courses_for(grants, classes, db_path)
            svc = build_service(classes, scope, db_path,
                                query_mode=(service_mode if explicit_mode else None))
            t0 = time.perf_counter()
            result = svc.search(s["query"], s["task_version_id"], top_k=k)
            latency = (time.perf_counter() - t0) * 1000.0
            citations = list(result.get("citations") or [])
            row = metrics.evaluate_sample(s, citations, k, allowed,
                                          latency_ms=latency)
            row["citations"] = [_cite_view(c) for c in citations[:k]]
            row["resolved"] = bool(result.get("resolved"))
            row["reason"] = result.get("reason")
            row["data_source"] = result.get("data_source")
            row["authz_scope"] = result.get("authz_scope")
            row["authz_reason"] = result.get("authz_reason")
            per_sample.append(row)
            if row["is_failure"]:
                failures.append({
                    "id": row["id"], "query": row["query"],
                    "relevance": row["relevance"],
                    "category": row["category"],
                    "course_code": row["course_code"],
                    "expected_evidence": row["expected_evidence"],
                    "retrieved_ids": row["retrieved_ids"],
                    "retrieved_courses": row["retrieved_courses"],
                    "failure_reasons": row["failure_reasons"],
                    "citations": row["citations"],
                })
    finally:
        libsvc._fts_query = original   # 必须恢复，避免污染同进程其它调用

    agg = metrics.aggregate(per_sample, k)
    return {
        "mode": service_mode,
        "k": k,
        "db_path": db_path,
        "golden_path": golden_path,
        "db_exists": True,
        "query_fn": getattr(qfn, "__name__", repr(qfn)),
        "metrics": agg,
        "per_sample": per_sample,
        "failures": failures,
    }


__all__ = ["load_dataset", "run_evaluation", "build_service", "build_scope",
           "allowed_courses_for", "read_grants", "resolve_query_fn",
           "normalize_mode", "DEFAULT_DB", "DEFAULT_GOLDEN"]
