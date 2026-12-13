# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07 语义等价证据组契约（可执行判定函数 + 契约文档同源）。

问题（为什么需要这一层）
------------------------
真实库 assets/real/library.db 里，同一页内容常常存在**多份物理副本**：
同一份 PPT 被导出成 pptx 与 pdf、教案有「预览版 / 正式版 / 周次版」、
习题与习题答案各存一份……实测（SAFE+indexed，char_count>=80，heading 非空）
9665 个 unit 中，按「同课程 + heading/body 归一化后完全相等」聚类后，
有 1841 个组包含 >=2 个成员，其中 ELEC 1379 组、ROB-OFL 244 组、
ROB-OP 200 组、RAG-V1 18 组。

如果标注只记一个 chunk_id，那么检索命中「同内容的另一份副本」时：
  * 按 chunk_id 精确匹配 -> Recall 变 0，被记成检索退化；
  * 但那不是检索错了，是标注口径错了。
反过来，如果放宽成「标题相似 / 同页附近 / 同一份文档」就算命中，那么
**真正的跨课程串课、同页不同小节串答案**也会被算成命中，Recall 被虚高。

契约（只有同时满足三条才算等价命中）
------------------------------------
  (C1) 同课程：citation.course_code == sample.course_code（严格相等）。
  (C2) 实际内容等价：citation 的 heading/body 与证据组内某个已审计成员的
       heading/body **归一化后相等**（见 normalize_text）。相似但不等价
       （差一个词、差一个数字、差一个小节）一律**不算**。
  (C3) 授权有效：citation 的 (doc_id, course_code) 必须被该样本 identity 的
       MaterialScope 放行（fail-closed：None / 空 scope / 自称 internal 但
       类型不受控 -> 一律不放行）。授权判定直接复用
       src.library.search.scope_admits，保证与 SQL 下推同源，不另立口径。

「相似页面不算」的边界：本契约不做任何 embedding / 模糊相似度 / 标题包含
判定。归一化只做「空白折叠 + 全角空格 + 零宽字符」这类**不改变字符序列
语义**的处理；不做同义词替换、不做大小写以外的字母归一、不做标点删除。
因此 heading/body 只要有一个字符不同，就不算等价 —— 这是刻意的保守。

公开 API
--------
  normalize_text(s) -> str
  evidence_group_key(course_code, heading, body) -> str        # sha256 组键
  EvidenceGroup          # 一个等价组的不可变视图
  load_evidence_groups(db_path, course_code=None) -> dict[key, EvidenceGroup]
  group_of(chunk_id, groups) -> Optional[EvidenceGroup]
  is_equivalent_citation(sample, citation, *, scope, groups, db_path=None)
      -> (bool, reason)    # 逐条判定，reason 可审计
  match_citations(sample, citations, k, *, scope, groups) -> dict
      # 给 metrics 用的等价命中集合：返回 expanded_expected（组内全部 chunk_id）
      # + equivalent_hits / exact_hits / near_miss（相似但不等价的命中，必须
      #   单列，用来证明「相似页面没有被悄悄算成命中」）

边界：只读真实库（mode=ro），不写任何业务表，不 import 业务写路径，
不读 .env / 凭据文件，不发网络请求，不装新依赖。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: 归一化：只做「不改变字符语义」的处理。
#:  * NFKC 之外不做任何字母/数字归一（避免把 ＩＲＢ２６００ 与 IRB2600 混为一谈
#:    以外的过度归一 —— 这两者本来就应视为同一型号，NFKC 已覆盖）；
#:  * 删除零宽字符与 BOM（它们不是可见内容）；
#:  * 全角空格 -> 半角空格，其余空白折叠成单个空格；
#:  * 首尾去空白。不做标点删除、不做同义词、不做大小写以外的改动。
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u2060"), None)
_WS = re.compile(r"\s+")

CHUNK_PREFIX = "REAL-"
CHUNK_ID_RE = re.compile(r"^REAL-(?P<doc>doc_[0-9a-z_]+)-(?P<unit>[0-9]+)$")

#: 契约版本，写进评测报告与冻结元数据，便于复核口径是否被偷换。
CONTRACT_VERSION = "rag-round07-equiv/1"


class EvidenceContractError(RuntimeError):
    """违反语义等价证据契约（非授权引用 / 证据缺失 / 口径不一致）。"""


def normalize_text(text: Any) -> str:
    """证据文本归一化（见模块 docstring 的边界说明，刻意保守）。"""
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text))
    s = s.translate(_ZERO_WIDTH)
    s = s.replace("\u3000", " ")
    return _WS.sub(" ", s).strip()


def evidence_group_key(course_code: Any, heading: Any, body: Any) -> str:
    """等价组键：同课程 + 归一化 heading/body 完全相等 -> 同键。

    用 sha256 而不是直接拿长文本做 dict 键，避免内存里塞满正文；
    键里显式包含 course_code，保证**跨课程同文不算同组**（C1 的一部分）。
    """
    payload = "\x1f".join((normalize_text(course_code),
                           normalize_text(heading),
                           normalize_text(body)))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvidenceMember:
    """等价组里的一个物理副本（= 一个可被检索命中的 chunk）。"""
    doc_id: str
    unit_index: int
    course_code: str
    heading: str
    body_text: str
    unit_kind: str = ""
    rel_path: str = ""

    @property
    def chunk_id(self) -> str:
        return "%s%s-%d" % (CHUNK_PREFIX, self.doc_id, self.unit_index)


@dataclass(frozen=True)
class EvidenceGroup:
    """一个语义等价组：同课程 + 内容归一化后相等的一组物理副本。"""
    key: str
    course_code: str
    heading_norm: str
    body_norm: str
    members: Tuple[EvidenceMember, ...] = field(default_factory=tuple)

    @property
    def chunk_ids(self) -> Tuple[str, ...]:
        return tuple(m.chunk_id for m in self.members)

    @property
    def doc_ids(self) -> Tuple[str, ...]:
        return tuple(dict.fromkeys(m.doc_id for m in self.members))

    @property
    def size(self) -> int:
        return len(self.members)

    def contains_chunk(self, chunk_id: str) -> bool:
        return str(chunk_id) in self.chunk_ids

    def member_for(self, chunk_id: str) -> Optional[EvidenceMember]:
        for m in self.members:
            if m.chunk_id == str(chunk_id):
                return m
        return None


def _connect_ro(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def load_evidence_groups(db_path: str, *, course_code: Optional[str] = None,
                         min_chars: int = 0,
                         only_safe_indexed: bool = True,
                         ) -> Dict[str, EvidenceGroup]:
    """从真实库加载等价组（只读）。

    口径与评测库一致：默认只取 sensitive_status='SAFE' 且
    extract_status='indexed' 的文档 —— 非 SAFE 的文档本来就不该被检索命中，
    把它们放进等价组会凭空放宽 Recall。
    """
    where = ["1=1"]
    params: List[Any] = []
    if only_safe_indexed:
        where.append("d.sensitive_status='SAFE' and d.extract_status='indexed'")
    if course_code:
        where.append("d.course_code = ?")
        params.append(str(course_code))
    if min_chars > 0:
        where.append("c.char_count >= ?")
        params.append(int(min_chars))
    sql = (
        "select c.doc_id, c.unit_index, c.unit_kind, c.heading, c.body_text,"
        " c.char_count, d.course_code, d.rel_path"
        " from contexts c join documents d on d.doc_id = c.doc_id"
        " where " + " and ".join(where)
    )
    buckets: Dict[str, List[EvidenceMember]] = {}
    con = _connect_ro(db_path)
    try:
        for r in con.execute(sql, params):
            body = r["body_text"] or ""
            if not normalize_text(body):
                continue  # 空正文 unit 不构成可用证据
            key = evidence_group_key(r["course_code"], r["heading"], body)
            buckets.setdefault(key, []).append(EvidenceMember(
                doc_id=str(r["doc_id"]),
                unit_index=int(r["unit_index"]),
                course_code=str(r["course_code"]),
                heading=r["heading"] or "",
                body_text=body,
                unit_kind=str(r["unit_kind"] or ""),
                rel_path=str(r["rel_path"] or ""),
            ))
    finally:
        con.close()

    groups: Dict[str, EvidenceGroup] = {}
    for key, members in buckets.items():
        members.sort(key=lambda m: (m.doc_id, m.unit_index))
        groups[key] = EvidenceGroup(
            key=key,
            course_code=members[0].course_code,
            heading_norm=normalize_text(members[0].heading),
            body_norm=normalize_text(members[0].body_text),
            members=tuple(members),
        )
    return groups


def group_of(chunk_id: str, groups: Mapping[str, EvidenceGroup],
             ) -> Optional[EvidenceGroup]:
    """chunk_id -> 所属等价组（O(1) 索引，构建一次即可）。"""
    idx = getattr(groups, "_chunk_index", None)
    if idx is None:
        idx = {}
        for g in groups.values():
            for m in g.members:
                idx[m.chunk_id] = g
        try:
            object.__setattr__(groups, "_chunk_index", idx)  # type: ignore[attr-defined]
        except Exception:  # dict 无法设属性时退回逐组扫描
            pass
    g = idx.get(str(chunk_id))
    if g is not None:
        return g
    for grp in groups.values():
        if grp.contains_chunk(chunk_id):
            return grp
    return None


def _field(c: Any, name: str) -> Any:
    if isinstance(c, Mapping):
        return c.get(name)
    return getattr(c, name, None)


def _chunk_id_of(citation: Any) -> str:
    cid = _field(citation, "chunk_id")
    if cid:
        return str(cid)
    doc_id = _field(citation, "doc_id")
    unit = _field(citation, "unit_index")
    if doc_id is not None and unit is not None:
        return "%s%s-%s" % (CHUNK_PREFIX, doc_id, unit)
    return ""


def _authorized(scope: Any, doc_id: str, course_code: str) -> bool:
    """授权判定（C3）：直接复用 SQL 下推的 Python 镜像，fail-closed。"""
    from src.library.search import scope_admits
    return bool(scope_admits(scope, doc_id, course_code))


def is_equivalent_citation(sample: Mapping[str, Any], citation: Any, *,
                           scope: Any,
                           groups: Mapping[str, EvidenceGroup],
                           ) -> Tuple[bool, str]:
    """判定单条 citation 是否等价命中该样本的证据组（C1+C2+C3 全满足）。

    返回 (ok, reason)。reason 是机器可读的短串，便于报告逐条复核：
      ok                    -> "equivalent"
      非等价                -> "course_mismatch" / "content_not_equivalent"
                              / "unauthorized" / "unresolved_chunk"
    注意：**相似页面不算**。只要 heading/body 归一化后不相等，
    即便同文档、同页、标题前缀相同，也判 content_not_equivalent。
    """
    cid = _chunk_id_of(citation)
    m = CHUNK_ID_RE.match(cid)
    if not m:
        return False, "unresolved_chunk"
    doc_id = m.group("doc")
    course = str(_field(citation, "course_code") or "")

    # C3 授权先判：越权引用无论内容多像都不能算命中（硬护栏优先）。
    if not _authorized(scope, doc_id, course):
        return False, "unauthorized"

    # C1 同课程。
    if course != str(sample.get("course_code") or ""):
        return False, "course_mismatch"

    # C2 实际内容等价：citation 所属组必须与样本证据组同键。
    expected = [str(x) for x in (sample.get("expected_evidence") or [])]
    expected_keys = set()
    for e in expected:
        g = group_of(e, groups)
        if g is not None:
            expected_keys.add(g.key)
    if not expected_keys:
        return False, "unresolved_chunk"
    g = group_of(cid, groups)
    if g is None:
        return False, "unresolved_chunk"
    if g.key not in expected_keys:
        return False, "content_not_equivalent"
    return True, "equivalent"


def match_citations(sample: Mapping[str, Any], citations: Sequence[Any],
                    k: int, *, scope: Any,
                    groups: Mapping[str, EvidenceGroup]) -> Dict[str, Any]:
    """把一次检索结果按契约折算成指标可用的命中结构。

    返回
      expanded_expected : 组内全部 chunk_id（= 契约口径下的可接受答案集）
      exact_hits        : 与标注 chunk_id 逐字相等的命中（旧口径，用于对照）
      equivalent_hits   : 满足 C1+C2+C3 的命中（新口径）
      near_miss         : **内容相似但不等价 / 跨课程 / 越权**的命中，单列审计
      equivalent_recall / exact_recall : 两种口径的召回（分母 = 期望证据数）
    """
    top = list(citations[:k])
    expected = [str(x) for x in (sample.get("expected_evidence") or [])]
    expanded: List[str] = []
    for e in expected:
        g = group_of(e, groups)
        if g is None:
            expanded.append(e)
        else:
            for cid in g.chunk_ids:
                if cid not in expanded:
                    expanded.append(cid)
    expanded_set = set(expanded)
    expected_set = set(expected)

    exact_hits: List[str] = []
    equivalent_hits: List[str] = []
    near_miss: List[Dict[str, str]] = []
    for c in top:
        cid = _chunk_id_of(c)
        if cid in expected_set:
            exact_hits.append(cid)
        ok, reason = is_equivalent_citation(sample, c, scope=scope, groups=groups)
        if ok:
            if cid not in equivalent_hits:
                equivalent_hits.append(cid)
        elif cid not in expected_set:
            near_miss.append({"chunk_id": cid, "reason": reason})

    # Recall 必须 <= 1.0：按**证据组覆盖**计数，而不是按 citation 条数。
    # 同一条证据组可能被多条同文副本同时命中，若按 citation 计数会得出 >1 的
    # 假召回（首版实测 1.06），那是口径 bug，不是检索变好。
    exp_groups = []
    for e in expected:
        g = group_of(e, groups)
        exp_groups.append(g.key if g is not None else ("chunk:" + e))
    n_exp_groups = len(dict.fromkeys(exp_groups)) or 1

    def _covered(hit_ids):
        covered = set()
        hit_set = set(hit_ids)
        for e in expected:
            g = group_of(e, groups)
            if g is not None:
                if any(cid in hit_set for cid in g.chunk_ids):
                    covered.add(g.key)
            elif e in hit_set:
                covered.add("chunk:" + e)
        return covered

    eq_covered = _covered(equivalent_hits)
    ex_covered = _covered(exact_hits)
    denom = max(1, len(expected))
    return {
        "expanded_expected": expanded,
        "exact_hits": exact_hits,
        "equivalent_hits": equivalent_hits,
        "near_miss": near_miss,
        "exact_recall": len(ex_covered) / float(n_exp_groups),
        "equivalent_recall": len(eq_covered) / float(n_exp_groups),
        "equivalent_precision": (len(equivalent_hits) / float(k)) if k > 0 else 0.0,
        "n_group_members": len(expanded),
        "n_expected_groups": n_exp_groups,
    }


def group_stats(groups: Mapping[str, EvidenceGroup]) -> Dict[str, Any]:
    """等价组统计（写进报告，证明契约不是空转）。"""
    sizes: Dict[int, int] = {}
    per_course: Dict[str, int] = {}
    multi = 0
    for g in groups.values():
        sizes[g.size] = sizes.get(g.size, 0) + 1
        if g.size > 1:
            multi += 1
            per_course[g.course_code] = per_course.get(g.course_code, 0) + 1
    return {
        "contract_version": CONTRACT_VERSION,
        "n_groups": len(groups),
        "n_multi_member_groups": multi,
        "size_histogram": {str(k): v for k, v in sorted(sizes.items())},
        "multi_member_groups_by_course": per_course,
        "n_chunks": sum(g.size for g in groups.values()),
    }


__all__ = [
    "CONTRACT_VERSION", "CHUNK_PREFIX", "CHUNK_ID_RE", "EvidenceContractError",
    "normalize_text", "evidence_group_key", "EvidenceMember", "EvidenceGroup",
    "load_evidence_groups", "group_of", "is_equivalent_citation",
    "match_citations", "group_stats",
]
