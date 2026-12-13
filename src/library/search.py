"""检索 / Search over the real library (full-text + filters + provenance).

三层检索，全部基于真实入库数据：
  1) search_contexts —— 文档单元（页/段）级命中：返回这一页讲什么、属于哪个章节。
  2) search_assets   —— 图片级命中：老师搜「示教器急停」能直接拿到可插入课件的图。
  3) search_by_kp    —— 知识点/章节/课程维度的浏览式检索（不是模糊匹配）。

中文检索用 bigram 展开（见 bigrams()），与 V2 既有 LexicalIndex 的思路一致。
所有结果都带来源：源目录 / 相对路径 / 第几页 / 标题 / 上一页下一���标题。
"""
from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import (TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence,
                    Tuple)

if TYPE_CHECKING:  # pragma: no cover - typing only; no runtime dependency on authz
    from src.authz import MaterialScope

# R3: the ONE controlled internal capability lives in the contract layer, never
# in src.authz (library must not depend on authz). is_internal_scope is a strict
# isinstance check; a forged look-alike object can no longer claim full-library.
from src.contracts.internal_scope import (KP_SOURCE_VERIFIED,
                                          is_internal_scope)

# occurrences 里 PPT 存 slide_index、PDF 存 page_index、Word 存 paragraph_index，
# 三者在 contexts 里统一叫 unit_index。任何把「图片」连到「上下文」的地方都必须用
# 这个表达式做键，否则 Word 图片永远 join 不上、来源位置全丢（真实踩过的坑）。
_UNIT_KEY = "coalesce(o.slide_index, o.page_index, o.paragraph_index)"

CJK = re.compile(r"[\u4e00-\u9fff]+")
ASCII_WORD = re.compile(r"[A-Za-z0-9_./+-]+")


def bigrams(text: str) -> List[str]:
    """把文本切成 FTS 可用的 token 序列（中文 bigram + ASCII 词，均小写）。"""
    if not text:
        return []
    tokens: List[str] = []
    for run in CJK.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i:i + 2])
    for w in ASCII_WORD.findall(text):
        tokens.append(w.lower())
    return tokens


def expand_for_fts(text: str) -> str:
    return " ".join(bigrams(text))


def _fts_query(query: str) -> Tuple[str, List[str]]:
    """OR 组合所有 bigram（召回），再由 score_context() 精确打分（排序）。

    为什么不用 AND：中文长查询 "示教器急停" 展开成 示教/教器/器急/急停，
    AND 会要求四个 bigram 全部出现且"器急"这种跨词 bigram 几乎不存在，
    结果必然为 0。改成 OR 后用命中的 bigram 覆盖率打分，既召回又不失准。
    """
    toks: List[str] = []
    seen = set()
    for t in bigrams(query):
        if t.strip() and t not in seen:
            seen.add(t)
            toks.append(t)
    if not toks:
        return "", []
    expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in toks)
    return expr, toks


def _dedupe_ids(values: Iterable[Any]) -> Tuple[str, ...]:
    """Order-preserving de-duplication of non-empty ids (mirrors MaterialScope)."""
    out: List[str] = []
    seen = set()
    for v in values or ():
        sid = "" if v is None else str(v)
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(sid)
    return tuple(out)


def scope_conditions(scope: "Optional[MaterialScope]",
                     alias: str = "d") -> Tuple[str, List[object]]:
    """SQL fragment + params that push a MaterialScope into WHERE (FILTER BEFORE RANK).

    RAG-REAL-AUTHZ-02 / RAG-AUTHZ-HARDEN-03. This is the ONE place that renders
    authorization into SQL, shared by every retrieval path (FTS search, chunk
    re-lookup, provenance, asset, documents, reuse, knowledge-point sources) so
    the paths cannot drift apart.

    THREE-WAY contract (reports/phase-01/authz-hardening-03-contract.md §1.1).
    There is exactly one meaning per input; there is NO "scope is None means no
    filter" branch any more - that legacy behaviour was the vulnerability:

      * scope is None        -> ("and 0 ", []) : "authorization could not be
                               determined" == "you may read nothing". Fails
                               CLOSED inside SQL. This is the HARDEN-03 change:
                               None used to render ("", []) (allow-all) and any
                               request path that merely forgot to inject a scope
                               silently searched the whole library.
      * scope.empty is True  -> ("and 0 ", []) : fail CLOSED inside SQL. Never
                               degrade to "no condition"; zero rows, and no query
                               plan that could be read as allow-all.
      * scope.internal is True -> ("", []) : an EXPLICIT offline-maintenance
                               credential (src.authz.internal.internal_scope,
                               reachable only from scripts/library/* and other
                               offline tools). It renders "no filter" because the
                               maintenance job legitimately needs the whole
                               library - but it can only be reached by building
                               that value object on purpose, never by passing
                               None or by forgetting a parameter. Static test
                               test_no_internal_scope_in_request_paths keeps the
                               symbol out of src/api/, src/agent/, src/rag/.
      * otherwise            -> "and (d.course_code in (?,..) or d.doc_id in (?,..)) "
                               with course_codes, then doc_ids + shared_doc_ids
                               (deduplicated). Empty categories are omitted
                               entirely - "in ()" is a SQLite syntax error, and a
                               constant like "1=1" would be an allow-all.
    The three grant kinds are OR-combined (any one admits the row) and the whole
    group is AND-ed with the caller's existing SAFE / indexed / root conditions.
    """
    if scope is None:
        # Fail closed. "I forgot to pass a scope" must never mean "all rows".
        return "and 0 ", []
    # R3: 任何「自称 internal」却不是唯一受控类型的对象，一律 fail closed。
    # 关键：MaterialScope 子类 / 带合法 course_codes 的伪造对象也不得走下面的
    # 正常授权分支（否则会渲染出 "and (d.course_code ...)" 而非全库，但仍属
    # 伪造特权对象被接受，task-4 的攻击断言要求一律 "and 0 " 0 命中）。
    if getattr(scope, "internal", False) and not is_internal_scope(scope):
        return "and 0 ", []
    # Explicit internal credential: offline maintenance only (see docstring).
    # Checked before .empty because InternalSystemScope is empty=False by design;
    # a scope may not claim BOTH internal and empty - empty wins below.
    if is_internal_scope(scope):
        return "", []
    # Duck-typed on purpose: an object without a trustworthy .empty is treated as
    # empty. "I don't know" must never mean "no filter".
    if bool(getattr(scope, "empty", True)):
        return "and 0 ", []
    courses = _dedupe_ids(getattr(scope, "course_codes", ()))
    doc_ids = _dedupe_ids(list(getattr(scope, "doc_ids", ()) or ())
                          + list(getattr(scope, "shared_doc_ids", ()) or ()))
    parts: List[str] = []
    params: List[object] = []
    if courses:
        parts.append("%s.course_code in (%s)" % (alias, ",".join("?" for _ in courses)))
        params.extend(courses)
    if doc_ids:
        parts.append("%s.doc_id in (%s)" % (alias, ",".join("?" for _ in doc_ids)))
        params.extend(doc_ids)
    if not parts:
        # Defensive: a scope that is not empty but renders nothing is a bug in the
        # value object; fail closed rather than silently allowing everything.
        return "and 0 ", []
    return "and (" + " or ".join(parts) + ") ", params


def scope_admits(scope: "Optional[MaterialScope]", doc_id: Any,
                 course_code: Any = None) -> bool:
    """Python-side mirror of scope_conditions(), used as defence in depth only.

    SQL is the enforcement point; this re-check exists so a mismatch between the
    FTS row and the documents table can never widen the result set.

    Mirrors the THREE-WAY contract of scope_conditions() exactly (HARDEN-03):
      * None            -> False : "cannot determine" is never "admit". This used
                           to return True (allow-all) - the very default that made
                           a forgotten scope a silent全库 read.
      * internal is True -> True : explicit offline-maintenance credential; it
                           matches the ("", []) fragment the SQL side renders.
      * empty is True   -> False
      * otherwise       -> membership over course_codes / doc_ids / shared_doc_ids
    """
    if scope is None:
        return False
    if is_internal_scope(scope):
        # The ONE controlled internal credential (offline tools only): no per-doc
        # restriction, mirroring the ("", []) fragment - the two sides must agree
        # or the defence-in-depth re-check would drop every row the SQL returned.
        return True
    # R3: 任何「自称 internal」却不是唯一受控类型的对象，一律 fail closed。
    # 关键：不得继续调用它的 admits_doc——伪造对象（普通类 / dataclass /
    # SimpleNamespace / MaterialScope 子类 / mock）可以自带一个返回 True 的
    # admits_doc，internal 分支拒绝后再走鸭子方法会造成二次放行（teammate-c
    # 红阶段探针实测）。带 internal 标记但类型不受控 == 攻击者，直接拒绝。
    if getattr(scope, "internal", False) and not is_internal_scope(scope):
        return False
    admits = getattr(scope, "admits_doc", None)
    if callable(admits):
        try:
            return bool(admits("" if doc_id is None else str(doc_id),
                               None if course_code is None else str(course_code)))
        except Exception:  # pragma: no cover - defensive
            return False
    if bool(getattr(scope, "empty", True)):
        return False
    did = "" if doc_id is None else str(doc_id)
    if did and (did in (getattr(scope, "doc_ids", ()) or ())
                or did in (getattr(scope, "shared_doc_ids", ()) or ())):
        return True
    return bool(course_code) and str(course_code) in (getattr(scope, "course_codes", ()) or ())


def _kp_source_table_ready(con) -> bool:
    """R2: knowledge_point_sources 是否存在且含 VERIFIED 行。

    表不存在 / 只有 NEEDS_REVIEW / 空来源行一律返回 False -> 检索层 0 命中，
    绝不回退到旧的 occurrences EXISTS 宽松绕法（那正是跨班泄漏的根因）。
    """
    try:
        row = con.execute(
            "select 1 from sqlite_master where type='table'"
            " and name='knowledge_point_sources'").fetchone()
        if row is None:
            return False
        return con.execute(
            "select 1 from knowledge_point_sources"
            " where review_status=? limit 1", (KP_SOURCE_VERIFIED,)).fetchone() is not None
    except sqlite3.Error:
        # 表被并发改动 / 损坏：fail closed，不把异常变成放行。
        return False


def _is_unfiltered(scope: "Optional[MaterialScope]") -> bool:
    """True only for an EXPLICIT internal credential: the one case that adds no WHERE.

    Used to decide whether the *secondary* metadata lookups inside asset() (which
    are built as bespoke SQL rather than going through scope_conditions) need to be
    constrained. None and empty both return False here, so a forgotten scope still
    gets the fail-closed treatment rather than the unconstrained one.
    """
    return is_internal_scope(scope)


def score_context(tokens: Sequence[str], heading: str, body: str, notes: str,
                  kp: str) -> Tuple[float, int]:
    """覆盖率打分：命中的查询 bigram 数 / 总数，标题命中额外加权。"""
    if not tokens:
        return 0.0, 0
    h, b, n, k = (heading or "").lower(), (body or "").lower(), (notes or "").lower(), (kp or "").lower()
    joined = h + "\n" + b + "\n" + n + "\n" + k
    hit = 0
    score = 0.0
    for t in tokens:
        tl = t.lower()
        if tl in joined:
            hit += 1
            score += 1.0
            if tl in h:
                score += 0.6
            if tl in n:
                score += 0.2
    coverage = hit / len(tokens)
    return score * coverage, hit


@dataclass
class ContextHit:
    doc_id: str
    unit_index: int
    unit_kind: str
    heading: str
    section: str
    notes: str
    snippet: str
    course_code: str
    course_name: str
    source_root: str
    rel_path: str
    slide_count: int
    score: float
    asset_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "doc_id": self.doc_id, "unit_index": self.unit_index,
            "unit_kind": self.unit_kind, "heading": self.heading,
            "section": self.section, "snippet": self.snippet,
            "course_code": self.course_code, "course_name": self.course_name,
            "source_root": self.source_root, "rel_path": self.rel_path,
            "score": round(self.score, 6), "asset_ids": self.asset_ids,
        }


@dataclass
class AssetHit:
    asset_id: str
    sha256: str
    ext: str
    width_px: Optional[int]
    height_px: Optional[int]
    byte_count: int
    store_path: str
    doc_id: str
    source_root: str
    rel_path: str
    course_code: str
    unit_index: Optional[int]
    heading: str
    section: str
    size_kind: str
    label: str
    description: str
    knowledge_points: List[str]
    score: float

    def to_dict(self) -> Dict[str, object]:
        return {
            "asset_id": self.asset_id, "sha256": self.sha256, "ext": self.ext,
            "width_px": self.width_px, "height_px": self.height_px,
            "byte_count": self.byte_count, "store_path": self.store_path,
            "doc_id": self.doc_id, "source_root": self.source_root,
            "rel_path": self.rel_path, "course_code": self.course_code,
            "unit_index": self.unit_index, "heading": self.heading,
            "section": self.section, "size_kind": self.size_kind,
            "label": self.label, "description": self.description,
            "knowledge_points": self.knowledge_points,
            "score": round(self.score, 6),
        }


class Library:
    """只读查询门面；写入由 ingest/annotate 负责。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        if not os.path.exists(db_path):
            raise FileNotFoundError("library db not found: " + db_path)
        self.con = sqlite3.connect(db_path)
        self.con.row_factory = sqlite3.Row

    def close(self) -> None:
        self.con.close()

    # --- 统计 -------------------------------------------------------
    def stats(self) -> Dict[str, object]:
        q = lambda sql, *a: self.con.execute(sql, a).fetchone()[0]
        return {
            "documents": q("select count(*) from documents"),
            "documents_indexed": q("select count(*) from documents where extract_status='indexed'"),
            "documents_unsupported": q("select count(*) from documents where extract_status='unsupported'"),
            "documents_failed": q("select count(*) from documents where extract_status='failed'"),
            "duplicate_paths": q("select count(*) from document_paths") - q("select count(*) from documents"),
            "assets": q("select count(*) from assets"),
            "occurrences": q("select count(*) from occurrences"),
            "contexts": q("select count(*) from contexts"),
            "knowledge_points": q("select count(distinct point) from knowledge_points"),
            "annotations": q("select count(*) from annotations"),
            "sensitive_blocked": q("select count(*) from documents where sensitive_status like 'BLOCKED%'"),
            "sensitive_review": q("select count(*) from documents where sensitive_status like 'NEEDS_REVIEW%'"),
        }

    def by_course(self) -> List[Dict[str, object]]:
        rows = self.con.execute(
            "select course_code, course_name, count(*) docs, sum(image_occurrences) imgs"
            " from documents group by 1,2 order by docs desc")
        return [dict(r) for r in rows]

    # --- 单元级检索 --------------------------------------------------
    def search_contexts(self, query: str, *, course: Optional[str] = None,
                        section: Optional[str] = None, limit: int = 10,
                        safe_only: bool = False,
                        material_scope: "Optional[MaterialScope]") -> List[ContextHit]:
        """单元级检索。

        safe_only=True 时只返回 sensitive_status='SAFE' 且 extract_status='indexed'
        的文档单元（RAG-REAL-DEFAULT-01）：NEEDS_REVIEW / BLOCKED / 未检查 /
        unsupported 一律进不了面向 Agent / 学生的检索链路。默认 False，保持
        教师端 /api/library/search 的既有行为不变（有回归测试锁住）。

        material_scope（RAG-AUTHZ-HARDEN-03）：**必填关键字，无默认值**。
        传 None 或 empty 一律 fail closed 返回 []；没有「不传则全库可见」的
        分支（那正是本轮要清除的宽松默认值）。授权条件下推到 WHERE，排在
        bm25 排序之前（FILTER BEFORE RANK）；只有显式的 internal 凭据
        （离线维护工具）才不过滤。
        不在这里事后过滤：事后丢弃会让 top-k 被越权文档挤占，还会泄漏
        「本来有 N 条命中」这个事实。
        """
        expr, tokens = _fts_query(query)
        if not expr:
            return []
        frag_probe, _ = scope_conditions(material_scope, "d")
        if frag_probe == "and 0 ":
            # fail closed：None / empty 都不查库，连 FTS 都不执行。
            return []
        sql = ("select f.doc_id, f.unit_index from assets_fts f "
               "join documents d on d.doc_id=f.doc_id where assets_fts match ? ")
        params: List[object] = [expr]
        if safe_only:
            # 授权/敏感过滤必须在排序之前（FILTER BEFORE RANK），不能事后丢弃。
            sql += "and d.sensitive_status='SAFE' and d.extract_status='indexed' "
        scope_sql, scope_params = scope_conditions(material_scope, "d")
        sql += scope_sql
        params.extend(scope_params)
        if course:
            sql += "and d.course_code=? "
            params.append(course)
        if section:
            sql += ("and exists(select 1 from contexts c2 where c2.doc_id=f.doc_id "
                    "and c2.unit_index=f.unit_index and c2.section=?) ")
            params.append(section)
        sql += "order by bm25(assets_fts) limit ?"
        params.append(max(limit * 20, 50))
        rows = self.con.execute(sql, params).fetchall()

        need = max(1, int(len(tokens) * 0.5 + 0.5))
        scored: List[Tuple[float, ContextHit]] = []
        for r in rows:
            c = self.con.execute(
                "select c.*, d.course_code, d.course_name, d.source_root, d.rel_path, d.slide_count "
                "from contexts c join documents d on d.doc_id=c.doc_id "
                "where c.doc_id=? and c.unit_index=?", (r["doc_id"], r["unit_index"])).fetchone()
            if c is None:
                continue
            if safe_only or (material_scope is not None):
                # 纵深防御：即使 FTS 行与 documents 表出现不一致，也不放行。
                d = self.con.execute(
                    "select sensitive_status, extract_status, course_code from documents"
                    " where doc_id=?", (r["doc_id"],)).fetchone()
                if d is None:
                    continue
                if safe_only and (d["sensitive_status"] != "SAFE"
                                  or d["extract_status"] != "indexed"):
                    continue
                if not scope_admits(material_scope, r["doc_id"], d["course_code"]):
                    continue
            kp = " ".join(x[0] for x in self.con.execute(
                "select point from knowledge_points k join occurrences o using(asset_id) "
                "where o.doc_id=? and " + _UNIT_KEY + "=?", (r["doc_id"], r["unit_index"])))
            score, hit = score_context(tokens, c["heading"] or "", c["body_text"] or "",
                                       c["notes_text"] or "", kp)
            if hit < need:
                continue
            assets = [x[0] for x in self.con.execute(
                "select asset_id from occurrences o where o.doc_id=? and " + _UNIT_KEY + "=?",
                (r["doc_id"], r["unit_index"]))]
            scored.append((score, ContextHit(
                doc_id=r["doc_id"], unit_index=r["unit_index"], unit_kind=c["unit_kind"],
                heading=c["heading"] or "", section=c["section"] or "",
                notes=c["notes_text"] or "",
                snippet=_snippet(c["body_text"] or c["notes_text"] or query, query),
                course_code=c["course_code"], course_name=c["course_name"],
                source_root=c["source_root"], rel_path=c["rel_path"],
                slide_count=c["slide_count"] or 0, score=score,
                asset_ids=assets,
            )))
        scored.sort(key=lambda t: (-t[0], t[1].doc_id, t[1].unit_index))
        return [h for _, h in scored[:limit]]

    # --- 图片级检索 --------------------------------------------------
    def search_assets(self, query: str = "", *, course: Optional[str] = None,
                      knowledge_point: Optional[str] = None, section: Optional[str] = None,
                      min_width: int = 0, limit: int = 20,
                      safe_only: bool = False,
                      material_scope: "Optional[MaterialScope]") -> List[AssetHit]:
        """按文本命中定位到「页」，再取该页图片；也支持纯知识点/课程筛选。

        safe_only=True 同样下推到页级检索，避免未审核资料的关联图片泄漏。

        material_scope（RAG-AUTHZ-HARDEN-03）：**必填关键字，无默认值**。
        None / empty 一律 0 命中（fail closed）；非空 = 授权条件下推到页级 SQL；
        只有显式 internal 凭据（离线维护工具）才不过滤。
        空查询分支（纯知识点/课程筛选）原来完全不过滤，是最容易被越权的一张门，
        这里同样必须下推。
        """
        if scope_conditions(material_scope, "d")[0] == "and 0 ":
            return []
        unit_keys: List[Tuple[str, int]] = []
        score_by_key: Dict[Tuple[str, int], float] = {}
        if query.strip():
            for hit in self.search_contexts(query, course=course, limit=limit * 3,
                                            safe_only=safe_only,
                                            material_scope=material_scope):
                key = (hit.doc_id, hit.unit_index)
                unit_keys.append(key)
                score_by_key[key] = hit.score
        else:
            # left join + WHERE 里的授权片段（而不是 inner join）：
            # 这样 scope=None 时行集与改造前完全一致（连无文档归属的孤儿
            # contexts 行都不会被顺手丢掉），只有 scope 非 None 时才靠
            # "d.course_code / d.doc_id in (...)" 把越权与孤儿行一起挡掉
            # （NULL 参与 IN 判定为 unknown，结果仍是排除 = fail closed）。
            sql = ("select o.doc_id, o.unit_index from contexts o "
                   "left join documents d on d.doc_id=o.doc_id where 1=1 ")
            params: List[object] = []
            scope_sql, scope_params = scope_conditions(material_scope, "d")
            sql += scope_sql
            params.extend(scope_params)
            if section:
                sql += " and o.section=?"
                params.append(section)
            sql += " order by o.doc_id, o.unit_index limit 500"
            for r in self.con.execute(sql, params):
                unit_keys.append((r["doc_id"], r["unit_index"]))
                score_by_key[(r["doc_id"], r["unit_index"])] = 0.0
        if knowledge_point:
            rows = self.con.execute(
                "select distinct o.doc_id, " + _UNIT_KEY + " as unit_index from knowledge_points k "
                "join occurrences o on o.asset_id=k.asset_id where k.point=?", (knowledge_point,))
            allowed = {(r["doc_id"], r["unit_index"]) for r in rows}
            unit_keys = [k for k in unit_keys if k in allowed]

        out: List[AssetHit] = []
        seen = set()
        for doc_id, unit_index in unit_keys:
            rows = self.con.execute(
                "select o.asset_id, o.size_kind, a.sha256, a.ext, a.width_px, a.height_px,"
                " a.byte_count, a.store_path, d.source_root, d.rel_path, d.course_code,"
                " c.heading, c.section,"
                " coalesce((select label from annotations an where an.asset_id=o.asset_id limit 1),'') as label,"
                " coalesce((select description from annotations an where an.asset_id=o.asset_id limit 1),'') as description "
                "from occurrences o join assets a using(asset_id) join documents d on d.doc_id=o.doc_id "
                "left join contexts c on c.doc_id=o.doc_id and c.unit_index=" + _UNIT_KEY + " "
                "where o.doc_id=? and " + _UNIT_KEY + "=?", (doc_id, unit_index))
            for r in rows:
                if r["asset_id"] in seen:
                    continue
                if min_width and (r["width_px"] or 0) < min_width:
                    continue
                if not scope_admits(material_scope, doc_id, r["course_code"]):
                    # 纵深防御：页级 SQL 已过滤，这里再挡一次表间不一致。
                    continue
                seen.add(r["asset_id"])
                kps = [x[0] for x in self.con.execute(
                    "select point from knowledge_points where asset_id=? limit 8", (r["asset_id"],))]
                out.append(AssetHit(
                    asset_id=r["asset_id"], sha256=r["sha256"], ext=r["ext"],
                    width_px=r["width_px"], height_px=r["height_px"],
                    byte_count=r["byte_count"], store_path=r["store_path"] or "",
                    doc_id=doc_id, source_root=r["source_root"], rel_path=r["rel_path"],
                    course_code=r["course_code"], unit_index=unit_index,
                    heading=r["heading"] or "", section=r["section"] or "",
                    size_kind=r["size_kind"] or "", label=r["label"] or "",
                    description=r["description"] or "", knowledge_points=kps,
                    score=score_by_key.get((doc_id, unit_index), 0.0),
                ))
            if len(out) >= limit:
                break
        out.sort(key=lambda h: (-h.score, h.asset_id))
        return out[:limit]

    def provenance(self, doc_id: str, unit_index: int, *,
                   material_scope: "Optional[MaterialScope]"
                   ) -> Optional[Dict[str, object]]:
        """按 (doc_id, unit_index) 回查完整来源（RAG-REAL-DEFAULT-01）。

        给 /api/rag/library 与 /api/rag/search?scope=library 的 chunks 补溯源
        字段用；不修改 ContextHit.to_dict()，既有 12 个真实库接口测试零回归。

        material_scope（RAG-AUTHZ-HARDEN-03）：**必填关键字，无默认值**。
        None / empty -> 返回 None（与「不存在」同形，既 fail closed 又不泄漏存在性）；
        非空 -> 条件下推到 WHERE，越权单元同样返回 None；只有显式 internal 凭据
        （离线维护工具）才不过滤。
        """
        from src.library.provenance import provenance_from_row
        if scope_conditions(material_scope, "d")[0] == "and 0 ":
            return None
        scope_sql, scope_params = scope_conditions(material_scope, "d")
        r = self.con.execute(
            "select c.doc_id, c.unit_index, c.unit_kind, c.heading, c.section,"
            " c.prev_heading, c.next_heading, c.body_text, c.notes_text,"
            " d.source_root, d.rel_path, d.abs_path, d.ext, d.course_code,"
            " d.course_name, d.sensitive_status, d.extract_status, d.warnings,"
            " d.slide_count, d.page_count"
            " from contexts c join documents d on d.doc_id=c.doc_id"
            " where c.doc_id=? and c.unit_index=?" + scope_sql,
            (doc_id, unit_index, *scope_params)).fetchone()
        if r is None:
            return None
        assets = [x[0] for x in self.con.execute(
            "select asset_id from occurrences o where o.doc_id=? and " + _UNIT_KEY + "=?",
            (doc_id, unit_index))]
        return provenance_from_row(r, assets)

    def asset(self, asset_id: str, *, material_scope: "Optional[MaterialScope]"
              ) -> Optional[Dict[str, object]]:
        """素材详情（RAG-REAL-AUTHZ-03）。

        material_scope **必填关键字，无默认值**。None / empty -> 返回 None
        （与「不存在」同形，fail closed 且不泄漏存在性）；非空 -> 授权条件下推
        WHERE；只有显式 internal 凭据（离线维护工具）才不过滤。

        越权素材与不存在素材都返回 None：调用方给出同形 404，不泄漏存在性。
        注意 occurrences/documents 是 left join，授权条件必须写成「不存在越权
        关联」，否则 left join 会把没有文档归属的素材也放进来。
        """
        if scope_conditions(material_scope, "d")[0] == "and 0 ":
            return None
        scope_sql, scope_params = scope_conditions(material_scope, "d")
        r = self.con.execute(
            "select a.*, o.doc_id, o.slide_index, o.page_index, o.paragraph_index,"
            " " + _UNIT_KEY + " as unit_index, o.size_kind, d.rel_path, d.source_root,"
            " d.course_code, d.course_name, c.heading, c.section,"
            " c.prev_heading, c.next_heading, c.body_text"
            " from assets a left join occurrences o using(asset_id)"
            " left join documents d on d.doc_id=o.doc_id"
            " left join contexts c on c.doc_id=o.doc_id and c.unit_index=" + _UNIT_KEY +
            " where a.asset_id=?" + scope_sql + " limit 1", (asset_id, *scope_params)).fetchone()
        if r is None:
            return None
        d = dict(r)
        # --- 跨文档元数据也要过授权（RAG-REAL-AUTHZ-02 补充，teammate-c 审查发现 1）---
        # 上面那条 SQL 只约束「被选中这一行的文档」。素材本身是跨文档共享的：
        # assets.first_doc_id、annotations.doc_id、knowledge_points->occurrences
        # 都可能指向别班文档。不一起约束，详情接口就成了一个元数据旁路。
        # scope=None 时下面每一段都退化成原语句（字节级不变）。
        if not _is_unfiltered(material_scope):
            d["first_doc_id"] = self._scoped_first_doc_id(
                d.get("first_doc_id"), material_scope)
        kp_sql = "select point from knowledge_points where asset_id=?"
        kp_params: List[object] = [asset_id]
        if not _is_unfiltered(material_scope):
            # PHASE-02 R2：只回显 VERIFIED 真实来源行在 scope 内的知识点。
            # 表不存在 / 只有 NEEDS_REVIEW / 孤儿行 -> 空列表（fail closed），
            # 绝不回退到 occurrences EXISTS 的跨班宽松绕法。
            if not _kp_source_table_ready(self.con):
                d["knowledge_points"] = []
            else:
                frag, frag_params = scope_conditions(material_scope, "d2")
                kp_sql = ("select distinct k.point from knowledge_points k"
                          " where k.asset_id=?"
                          " and exists(select 1 from knowledge_point_sources s"
                          " join documents d2 on d2.doc_id=s.doc_id"
                          " where s.asset_id=k.asset_id and s.point=k.point"
                          "   and s.review_status=? and s.doc_id is not null"
                          "   and s.doc_id<>'' " + frag + ")")
                kp_params = [asset_id, KP_SOURCE_VERIFIED, *frag_params]
                d["knowledge_points"] = [x[0] for x in self.con.execute(kp_sql, kp_params)]
        else:
            d["knowledge_points"] = [x[0] for x in self.con.execute(kp_sql, kp_params)]
        ann_sql = ("select method, model, label, description, teaching_use, confidence, created_at"
                   " from annotations where asset_id=?")
        ann_params: List[object] = [asset_id]
        if not _is_unfiltered(material_scope):
            frag, frag_params = scope_conditions(material_scope, "d2")
            if frag:
                ann_sql = ("select a2.method, a2.model, a2.label, a2.description,"
                           " a2.teaching_use, a2.confidence, a2.created_at"
                           " from annotations a2 where a2.asset_id=?"
                           " and exists(select 1 from documents d2"
                           " where d2.doc_id=a2.doc_id " + frag + ")")
                ann_params = [asset_id, *frag_params]
        d["annotations"] = [dict(x) for x in self.con.execute(ann_sql, ann_params)]
        return d

    def _scoped_first_doc_id(self, first_doc_id: object,
                             material_scope: "MaterialScope") -> Optional[str]:
        """first_doc_id 是本素材首次出现的文档，未必是当前命中的文档。

        它在 scope 之外时不回显（置 None），但字段仍在——调用方形状不变，
        也不因为「有没有这个字段」泄漏存在性。
        """
        if not first_doc_id:
            return None
        row = self.con.execute(
            "select course_code from documents where doc_id=?", (first_doc_id,)).fetchone()
        course_code = row["course_code"] if row is not None else None
        admits = getattr(material_scope, "admits_doc", None)
        if not callable(admits):
            return None
        try:
            return str(first_doc_id) if admits(first_doc_id, course_code) else None
        except Exception:
            return None

    def top_knowledge_points(self, limit: int = 30, *,
                             material_scope: "Optional[MaterialScope]"
                             ) -> List[Dict[str, object]]:
        """高频知识点排行（PHASE-02 R2）：**只统计 VERIFIED 真实来源在 scope 内**的行。

        material_scope **必填关键字，无默认值**（RAG-AUTHZ-HARDEN-03 §1.3）。

        为什么不再绕 occurrences
        ------------------------
        knowledge_points 只有 (asset_id, point, source)，没有 doc_id。旧口径用
        exists(occurrences -> documents) 判断「至少一条来源文档在 scope 内」，
        于是同一张图片跨课程复用时，**别班来源的知识点**会被算作本班可见
        （R2 跨班泄漏根因）。现在只认 knowledge_point_sources 里
        review_status='VERIFIED' 且 s.doc_id 在 scope 内的来源行。

        计数口径
        --------
        n = **知识点的行数**（count(*) over knowledge_points，按 point 分组），
        不是文档数、也不是 distinct asset 数。用 EXISTS 只判断「至少有一条
        VERIFIED 来源行在 scope 内」，不参与计数乘数，保持改造前的行计数口径。

        fail closed
        -----------
        * None / empty -> []（0 行），不查库。
        * knowledge_point_sources 表不存在 / 无 VERIFIED 行 -> []（不抛异常）。
        * NEEDS_REVIEW / 孤儿 / doc_id 为空的来源行一律不公开：WHERE 条件里
          review_status='VERIFIED' 且 s.doc_id 非空且 documents 表存在。
        * 只有显式 internal 凭据（离线维护工具）才按全库统计（基线不裁剪）。
        """
        if scope_conditions(material_scope, "d")[0] == "and 0 ":
            return []
        if _is_unfiltered(material_scope):
            rows = self.con.execute(
                "select point, count(*) n from knowledge_points group by 1"
                " order by n desc limit ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        if not _kp_source_table_ready(self.con):
            # 表不存在 / 只有 NEEDS_REVIEW：fail closed，绝不回退 occurrences 宽绕法。
            return []
        frag, frag_params = scope_conditions(material_scope, "d")
        # 同一渲染器下推：scope 片段原样嵌进 EXISTS 子查询，别名用 d。
        # s.doc_id 直接作为来源文档 id，与 knowledge_points.asset_id 的真实来源行匹配。
        sql = ("select k.point, count(*) n from knowledge_points k"
               " where exists(select 1 from knowledge_point_sources s"
               " join documents d on d.doc_id=s.doc_id"
               " where s.asset_id=k.asset_id and s.point=k.point"
               "   and s.review_status=? and s.doc_id is not null"
               "   and s.doc_id<>'' " + frag + ")"
               " group by 1 order by n desc limit ?")
        rows = self.con.execute(sql, (KP_SOURCE_VERIFIED, *frag_params, limit)).fetchall()
        return [dict(r) for r in rows]

    def doc_exists(self, doc_id: object) -> bool:
        """这份文档是否存在于**真实教学库**（只读，不加授权判断）。

        给授权管理服务做跨库引用校验用（contract §2.4）：material grant 的
        doc_id 没有真实外键，写入前必须证明它在教学库里确实存在，否则会存下
        一条指向空气的授权行。

        刻意**不做**授权判断：这是「库里有没有这份文档」的存在性事实，
        不是「当前调用方能不能看它」。把 scope 混进来会让 ADMIN 无法为别的班
        授权（ADMIN 自己也受检索 scope 约束，见 §1.2）。

        只执行一条 SELECT；空 / None 一律 False，不抛异常。
        """
        did = "" if doc_id is None else str(doc_id).strip()
        if not did:
            return False
        row = self.con.execute(
            "select 1 from documents where doc_id=? limit 1", (did,)).fetchone()
        return row is not None

    def doc_course(self, doc_id: object) -> str:
        """这份文档在真实教学库里所属的 course_code；不存在或未标注返回空串。

        为什么需要它：
          发布时要核对「文档真实所属课程」与「任务声明的课程」是否一致。
          只查存在性不够 —— 一份属于 A 课程的文档，不能因为任务写了 B 课程、
          而 B 课程对本班有授权，就被当成可发布材料。那等于用一个不相关的
          课程授权解锁了别的课程文档。

        只执行一条 SELECT；任何异常都返回空串（调用方据此 fail closed）。
        """
        did = "" if doc_id is None else str(doc_id).strip()
        if not did:
            return ""
        try:
            row = self.con.execute(
                "select course_code from documents where doc_id=? limit 1",
                (did,)).fetchone()
        except Exception:
            return ""
        return str(row[0] or "") if row is not None else ""

    def needs_review_documents(self, *, material_scope: "Optional[MaterialScope]"
                               ) -> List[Dict[str, object]]:
        """敏感清单（BLOCKED / NEEDS_REVIEW / 未检查），只返回 scope 内文档。

        material_scope **必填关键字**。None / empty -> []（fail closed）；
        非空 -> 同一个 scope_conditions 渲染器下推；只有显式 internal 凭据
        （离线维护工具）才返回全库。

        这是给 /api/library/sensitive 用的（§1.2：教师只能看 scope 内，
        跨班 = 空），把「全库敏感清单」这张门收进 Library 内部，
        与其余检索入口共用同一套授权口径，不再让 HTTP 层自己写 SQL。
        """
        if scope_conditions(material_scope, "d")[0] == "and 0 ":
            return []
        frag, frag_params = scope_conditions(material_scope, "documents")
        sql = ("select doc_id, source_root, rel_path, course_code, extract_status,"
               " sensitive_status, sensitive_hits from documents"
               " where (sensitive_status like 'BLOCKED%'"
               " or sensitive_status like 'NEEDS_REVIEW%'"
               " or sensitive_status = '未检查')" + frag +
               " order by sensitive_status, rel_path")
        return [dict(r) for r in self.con.execute(sql, frag_params)]


def _snippet(text: str, query: str, width: int = 90) -> str:
    text = " ".join((text or "").split())
    if not text:
        return ""
    for tok in bigrams(query):
        i = text.find(tok)
        if i >= 0:
            start = max(0, i - width // 3)
            return text[start:start + width]
    return text[:width]
