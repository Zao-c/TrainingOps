# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：FTS 表达式构造（从 retrieval.py 原样平移）。

这一层把「已经归一化的查询词」变成一条 FTS5 MATCH 表达式。它只负责**表达式**，
不执行 SQL、不看授权、不排序——授权条件由服务层 `_SQL` 下推，这里绝不触碰。

结构（可解释、可审计）::

    [ASCII/数字支路 OR]  [术语短语支路 OR]  [高质量 bigram 支路 OR]

关键纪律（平移时一条都不能改）
------------------------------
* 全部子句用 OR，**不做多锚点 AND 强制共现**。实测反例：查询
  「报警号是多少（没写 10036）」与「转数计数器更新」同时命中两个真实锚点时，
  AND 会把只含其中一个锚点的正确证据页直接排除（Q04 由 4/4 命中退化为 0）。
* 术语短语（连续 bigram）作为精确匹配加分项，与 bigram OR 并列。
* ASCII/数字 token 单独成支路，保证报警号 / 型号这类高区分度查询不被口语淹没。
* 无有效 token 且命中「库外实体特征」-> ("", [])，服务据此拒答。
* `baseline_fts_query()` 原样委托 src.library.search._fts_query，作为 A/B 对照。

依赖注入的用意
--------------
本模块不 import 常量，而是由 retrieval.py 在**调用时**把当前常量传进来。
原因见 query_norm 的模块注释：NO_ANSWER_MARKERS 是可被 monkeypatch 的，
任何"导入时快照常量"的写法都会让那个开关失效。
"""
from __future__ import annotations

from typing import List, Tuple

from src.library.search import _fts_query as _library_fts_query
from src.library.search import bigrams as _bigrams

from src.rag.query_units import query_norm as QN

#: 至少要有这么多高质量 token 才允许构造 OR 组；低于则倾向拒答。
MIN_QUALITY_TOKENS = 2
#: OR 组最多保留多少个高质量 token，防止长问句退化成「任意词检索」。
#: 注意：上限过高会把通用 bigram（得的/多少/那个）重新放回检索，实测会
#: 抬高无关引用率；这里保守取 16，略高于典型术语查询的实义 bigram 数。
MAX_OR_TERMS = 16
#: 参与 bm25 打分的正文列（不含 notes：同文多副本的 notes 长度差异会扭曲排序）。
#: 注意：限定列会改变 bm25 的文档长度基准，实测会削弱部分证据页的召回，
#: 因此默认**不**限定列（SCORED_COLUMNS = () 表示全列），保留为可配置项，
#: 供后续在完整评测集上做 A/B 后显式开启。
SCORED_COLUMNS: Tuple[str, ...] = ()


def column_filter(scored_columns=SCORED_COLUMNS) -> str:
    """返回 '' 或 '{heading body} : ' 形式的列限定前缀。"""
    if not scored_columns:
        return ""
    return "{" + " ".join(scored_columns) + "} : "


def build_fts_query(query: str, *, terms) -> Tuple[str, List[str]]:
    """可解释查询表达式；(expr, tokens) 与 _fts_query 同形。

    `terms` 是 retrieval 模块的"常量绑定器"（_bind_terms() 的返回），
    这样本模块永远读到**当前的** STOPWORD_CHARS / DOMAIN_TERMS /
    NO_ANSWER_MARKERS（可被 monkeypatch）。
    """
    raw = str(query or "")
    anchors = QN.find_anchors(raw, terms.alias_map)

    # 高质量 bigram（去停用字、去单字、保序去重）
    scored: List[Tuple[float, int, str]] = []
    seen = set()
    for i, t in enumerate(_bigrams(raw)):
        if t in seen:
            continue
        seen.add(t)
        sc = QN.quality_score(t, stopword_chars=terms.stopword_chars,
                              domain_terms=terms.domain_terms)
        if sc > 0:
            scored.append((sc, i, t))
    scored.sort(key=lambda x: (-x[0], x[1]))
    keep = [t for _, _, t in scored[:terms.max_or_terms]]

    # ASCII / 数字 token（型号、报警号、缩写）
    ascii_keep = [t for t in QN.ascii_tokens(raw)
                  if QN.quality_score(t, stopword_chars=terms.stopword_chars,
                                      domain_terms=terms.domain_terms) > 0]

    # 领域术语短语（最长术语优先、最多 4 个），作为精确匹配的加分项
    phrases: List[str] = []
    for a in anchors[:4]:
        p = QN.term_to_phrase(a, _bigrams)
        if p and p not in phrases:
            phrases.append(p)

    has_no_answer_marker = any(m.lower() in raw.lower()
                               for m in terms.no_answer_markers)

    # 保守拒答：命中「库外实体 / 虚构报警码」特征且没有任何领域锚点 -> 0 命中。
    # 领域锚点存在时（例如真实存在的 10036 报警）不触发，避免误拒真实报警号。
    if has_no_answer_marker and not anchors:
        return "", []

    clauses: List[str] = []
    for t in ascii_keep:
        clauses.append(QN.quote_token(t))
    for p in phrases:
        clauses.append(p)
    for t in keep:
        clauses.append(QN.quote_token(t))

    # 保序去重
    uniq: List[str] = []
    for c in clauses:
        if c not in uniq:
            uniq.append(c)

    if not uniq:
        return "", []
    # 有效信息量下限：单个通用 bigram 不足以支撑一次检索（倾向拒答）。
    if len(keep) + len(ascii_keep) + len(phrases) < terms.min_quality_tokens:
        return "", []

    expr = column_filter(terms.scored_columns) + "(" + " OR ".join(uniq) + ")"
    # tokens 返回实际参与匹配的 token 列表（供观测 / 单测；服务只消费 expr）
    tokens = list(anchors) + ascii_keep + keep
    # 去重保序
    toks_uniq: List[str] = []
    for t in tokens:
        if t not in toks_uniq:
            toks_uniq.append(t)
    return expr, toks_uniq


def baseline_fts_query(query: str) -> Tuple[str, List[str]]:
    """原始 FTS5 OR-of-bigrams 基线，原样委托 src/library/search._fts_query。

    保留它是为了让 A/B 有唯一、可复核的对照函数；本模块绝不改写它。
    """
    return _library_fts_query(query)
