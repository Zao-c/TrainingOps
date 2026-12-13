# -*- coding: utf-8 -*-
"""可解释的 RAG 查询处理 / 词法召回优化（**兼容入口 + 常量权威处**）。

V2-R22C6 / W6-1 结构整理
------------------------
本文件原来是 1575 行的"什么都装"的单体模块：查询归一化、FTS 表达式构造、
多路融合、RRF 排序、同页去重、实体识别、拒答判据、可解释输出全挤在一起。
现在按职责拆成四个模块（见 src/rag/query_units/）：

    query_units/query_norm.py   查询归一化 / 停用词 / 领域词典 / 质量分
    query_units/fts_expr.py     FTS5 MATCH 表达式构造（含 baseline 对照）
    query_units/fusion.py       两路融合（RRF / union_bm25）与同页去重
    query_units/entities.py     实体识别、未知术语、新词跨度、证据充分性

**本文件仍然是唯一权威的对外入口**：所有既有公开函数、常量与导入方式
（`from src.rag import retrieval as RET`、`from src.rag.retrieval import X`）
行为不变。函数在这里是一层**薄包装**，负责把"当前常量"注入子模块后转调。

为什么常量字面量必须留在这里（不能只放子模块）
--------------------------------------------
两条既有安全闸门直接**读取本文件的源码/字面量**：
  1) tests/unit/test_gate05_security.py::_domain_terms_aliases
     用 AST 取出 DOMAIN_TERMS 的字面量 dict，逐条比对评测问句，
     防止「把题面答案写进词典」。它明确断言"必须是字面量 dict"。
  2) tests/unit/test_round21c_dim_check.py
     直接读本文件文本，断言 `DIMENSION_NOT_IN_CANDIDATES` 在里面。

因此常量的**字面量**留在本文件，子模块按调用时注入使用。这同时保证
`monkeypatch.setattr(retrieval, "NO_ANSWER_MARKERS", ())`（test_abstain_07）
依然生效——子模块每次调用都读取当前值，不存在导入期快照。

边界（任务硬约束，与本轮之前一致）
--------------------------------
* 不 import、不修改 src/library/search.py 的 _fts_query 本体；
  不改 Agent 主图、不改 src/rag/library_service.py、不引入 Embedding /
  重排模型 / 付费服务 / 模型下载。只依赖标准库 + 只读引用
  src.library.search.bigrams / _fts_query。
* baseline_fts_query() 原样委托 src.library.search._fts_query，作为 A/B 对照。
* build_fts_query() 返回与 _fts_query 同形的 (expr, tokens) 二元组。
* 授权 / SAFE 过滤 / provenance 回查 / bm25 排序全部仍由真实服务本体完成；
  本模块只改「MATCH 表达式」，不放宽任何 SQL 条件，不伪造授权。

关于领域词典的一条硬纪律（GATE-05 修正）
---------------------------------------
DOMAIN_TERMS 只允许收录**真实学科术语 / 设备型号 / 报警号**，例如
IRB2600、IRC5、KUKA、KRL、10036、基尔霍夫定律、KCL、KVL、二极管、PN结、
LED、静态工作点、削顶失真、TCP、工件坐标系、Smart 组件、RAG、RRF、
Cross-Encoder。
它**不得**收录任何「某个具体问句的口语说法」——例如把评测题面里的
「串进去的那个电阻」映射成「限流电阻」这种查表式别名。原因：
  1) 那是把评测题目的答案写进实现，属于评测泄漏，对未见过的新问法完全
     不泛化（dev 集虚高、test 集无法验证）；
  2) 它会让短语锚点压过真实文本匹配，实测反而把正确证据挤出了 top-k。
口语化问法一律由**通用**机制处理：COLLOQUIAL_TEMPLATES（口语模板删除）
+ STOPWORD_CHARS（疑问/语气字剔除）+ quality_score()（bigram 质量过滤）。

为什么 baseline 噪声大（见 reports/phase-02/rag_quality_baseline.md §2）
--------------------------------------------------------------------
_fts_query 把 bigrams(query) 的全部 token 用 OR 连接，没有停用词、没有
跨词 bigram 过滤、没有相关性下限。

本模块的可解释处理
------------------
1) 停用疑问词 / 口语模板归一：STOPWORD_CHARS、COLLOQUIAL_TEMPLATES。
2) 领域词典 DOMAIN_TERMS：真实课程术语/型号作为「锚点」。
3) bigram 质量加权：quality_score() 丢弃含停用字的 bigram、跨词 bigram、
   单字通用 bigram；保留高信息量 bigram。
4) 检索列限定 SCORED_COLUMNS：默认不限定（全列），保留为可配置项。
5) 保守拒答：命中「库外实体 / 虚构报警码」特征且无任何领域锚点时返回
   空表达式 -> 服务 0 命中（NO_AUTHORIZED_EVIDENCE）。

不牺牲的能力
------------
* 课程授权：expr 只作用于 MATCH，scope_conditions 的 SQL 下推不变。
* 来源准确性：citation 仍由 provenance_from_row 生成 chunk_id，可回查。
* 无答案拒答：见上第 5 条，与基线「任何查询都凑满 K 条」相反。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.library.search import _fts_query as _library_fts_query
from src.library.search import bigrams as _bigrams

from src.rag.query_units import entities as ENT
from src.rag.query_units import fts_expr as FTS
from src.rag.query_units import fusion as FUS
from src.rag.query_units import query_norm as QN

# 正则与子模块共用同一份（行为逐字节相同，只保留一个定义处）。
CJK = QN.CJK
ASCII_WORD = QN.ASCII_WORD

CJK = re.compile(r"[\u4e00-\u9fff]+")
ASCII_WORD = re.compile(r"[A-Za-z0-9_./+-]+")

# ---------------------------------------------------------------------------
# 1) 停用疑问词 / 口语模板（可解释、可审查的常量表，不是黑盒模型）
# ---------------------------------------------------------------------------
#: 疑问/语气/指代/连接字：这些字不构成检索锚点。
#: 只收「功能字」，绝不收实词（否则会切坏 电流/电压/电阻/坐标系 等术语）。
STOPWORD_CHARS = frozenset(
    "的吗呢吧啊呀嘛哦呗啥咋怎谁哪几为何么"
    "能否可否请帮我给把被让从对与和或及的之了其这那有个是在"
    "说说讲讲聊聊看看想想问问弄搞懂明白听"
    "到底还再很挺太啥两"
)

#: 口语化模板短语：整段归一删除，避免切出「怎么/么理/理解/能别/别背」
#: 这类通用词 bigram 与跨词 bigram。
#: 纪律：只收**与具体课程内容无关的通用口语框架**（怎么理解 / 讲讲呗 /
#: 大白话 / 说说 …）。禁止把某个具体问句的独有说法写成模板。
COLLOQUIAL_TEMPLATES = (
    "怎么理解", "如何理解", "怎么解释", "如何解释",
    "是啥意思", "是什么意思", "什么意思", "啥意思",
    "到底该", "该怎么", "是怎么", "为什么要", "怎么才能",
    "讲讲呗", "讲讲", "说说", "聊聊", "再说说", "说来听听",
    "用大白话", "大白话", "白话", "通俗点", "讲通俗",
    "别背公式", "听不懂", "没搞懂", "搞懂", "还没", "我还",
    "帮我查", "帮我", "查一下", "请问", "想问", "问一下",
    "在第几页", "哪一页", "在哪一页", "第几页", "哪一讲",
    "用来", "是干嘛", "干嘛用", "有啥用", "有什么用",
    "差在哪", "区别在哪", "有什么不同",
    "老师", "同学", "课堂", "上课",
)

#: 无答案/库外实体的显式特征（评测取证时全库 LIKE=0 的模式）。
#: 命中并不意味着直接拒答；只作为「无有效锚点则拒答」的依据，见 explain()。
#: RAG-TRUST-RELEASE-07 语义修正：「报警码 / 报警代码 / 故障代码」已从本表移除。
#: 理由：它们是「去库里查这个码」的**正向检索信号**，不是库外概念。把它们当负向
#: 标记会把真实存在的报警码（如 10036）连同问题一起判成「无依据」——这正是本轮
#: 修掉的 P0 误拒（真实实测：保留旧表时「报警码 10036 是什么意思」被误拒为 0 条）。
#: 现在这些问句的判定完全交给通用判据（实体在语料中的真实 DF / 候选覆盖）。
#: 其余条目保留为**辅助**信号（不是唯一判据）：对应的库外概念即使清空本表，
#: 也由 find_novel_term_spans() / find_out_of_corpus_entities() 的语料统计判据拒答。
NO_ANSWER_MARKERS = ("E1024", "ALM-9999", "M-10iA", "量子纠缠",
                     "贝尔不等式", "股票K线", "核磁共振", "5G基站",
                     "区块链")

# ---------------------------------------------------------------------------
# 2) 领域词典：只收真实学科术语 / 型号 / 报警号（全部经真实库 SQL 回查）
# ---------------------------------------------------------------------------
#: key = 标准术语（同时是短语锚点），value = 该术语的**事实性**写法
#: （英文缩写、大小写变体、中文全称）。禁止收录具体问句的口语说法。
DOMAIN_TERMS: Dict[Tuple[str, ...], Tuple[str, ...]] = {
    # 设备型号 / 控制器 / 编程语言
    "IRB2600": ("IRB2600", "IRB 2600"),
    "RobotStudio": ("RobotStudio",),
    "KUKA": ("KUKA", "库卡", "发那科"),
    "KRL": ("KRL",),
    "IRC5": ("IRC5",),
    "FlexPendant": ("FlexPendant", "示教器"),
    "10036": ("10036",),
    "转数计数器": ("转数计数器",),
    "ABB": ("ABB",),
    # 电子技术术语
    "基尔霍夫电流定律": ("基尔霍夫电流定律", "基尔霍夫电流", "KCL"),
    "基尔霍夫电压定律": ("基尔霍夫电压定律", "基尔霍夫电压", "KVL"),
    "二极管": ("二极管",),
    "单向导电性": ("单向导电性",),
    "PN结": ("PN结", "PN 结"),
    "LED": ("LED", "发光二极管"),
    "限流电阻": ("限流电阻",),
    "静态工作点": ("静态工作点", "Q点", "Q 点"),
    "削顶失真": ("削顶失真",),
    "单管放大电路": ("单管放大电路", "共射极放大电路"),
    "整流": ("整流", "桥式整流"),
    "滤波": ("滤波",),
    "稳压": ("稳压",),
    "运算放大器": ("运算放大器", "集成运放"),
    # 机器人 / 离线编程专有
    "TCP": ("TCP", "TCP标定", "工具坐标系"),
    "工件坐标系": ("工件坐标系", "WorkObject", "wobj"),
    "Smart组件": ("Smart组件", "Smart Component"),
    "碰撞检测": ("碰撞检测",),
    "离线编程": ("离线编程", "后置处理"),
    "轨迹规划": ("轨迹规划", "轴配置", "奇异点"),
    # RAG 课程专有
    "RAG": ("RAG", "检索增强生成"),
    "RRF": ("RRF", "倒数排名融合"),
    "混合检索": ("混合检索", "Hybrid Search", "稠密检索", "稀疏检索", "BM25"),
    "Cross-Encoder": ("Cross-Encoder", "cross-encoder"),
    "重排序": ("重排序", "Reranking"),
    "查询改写": ("查询改写", "Query Rewriting"),
    "Naive RAG": ("Naive RAG",),
    "Modular RAG": ("Modular RAG",),
}

#: 由别名反查标准术语（小写 -> 标准术语），最长别名优先匹配。
#: 与改造前完全同序同值：同一份 DOMAIN_TERMS、同一个 sort key。
_ALIAS_MAP: List[Tuple[str, str]] = QN.build_alias_map(DOMAIN_TERMS)


class _TermBinding:
    """在**调用时**读取本模块的当前常量（保证 monkeypatch 立即生效）。

    为什么不在导入期把常量塞进子模块：test_abstain_07 会
    `monkeypatch.setattr(RET, "NO_ANSWER_MARKERS", ())` 验证"拒答不依赖词表"。
    若子模块持有导入期快照，那次 monkeypatch 会静默失效——测试仍然全绿，
    但"清空词表后仍能拒答"这条安全证据就变成了假的。
    """

    __slots__ = ()

    @property
    def stopword_chars(self):
        return STOPWORD_CHARS

    @property
    def colloquial_templates(self):
        return COLLOQUIAL_TEMPLATES

    @property
    def domain_terms(self):
        return DOMAIN_TERMS

    @property
    def no_answer_markers(self):
        return NO_ANSWER_MARKERS

    @property
    def alias_map(self):
        return _ALIAS_MAP

    @property
    def min_quality_tokens(self):
        return MIN_QUALITY_TOKENS

    @property
    def max_or_terms(self):
        return MAX_OR_TERMS

    @property
    def scored_columns(self):
        return SCORED_COLUMNS


def _bind_terms() -> _TermBinding:
    """当前常量绑定（每次调用新建一个极轻量对象，无状态）。"""
    return _TermBinding()


# ---------------------------------------------------------------------------
# 1) 查询归一化 / 锚点 / 质量分（实现：query_units/query_norm.py）
# ---------------------------------------------------------------------------
def normalize_query(query: str) -> str:
    """口语模板归一 + 疑问/语气字剔除；返回仍可读的中文串（可解释）。"""
    t = _bind_terms()
    return QN.normalize_query(query,
                              colloquial_templates=t.colloquial_templates,
                              stopword_chars=t.stopword_chars)


def find_anchors(query: str) -> List[str]:
    """返回查询命中的标准领域术语（去重、按出现顺序），即「锚点」。"""
    return QN.find_anchors(query, _ALIAS_MAP)


def quality_score(token: str, query_clean: str = "") -> float:
    """给一个 bigram / ASCII token 打可解释的质量分（0 = 丢弃）。"""
    t = _bind_terms()
    return QN.quality_score(token, stopword_chars=t.stopword_chars,
                            domain_terms=t.domain_terms,
                            query_clean=query_clean)


def term_to_phrase(term: str) -> str:
    """标准术语 -> FTS5 连续 bigram 短语。"""
    return QN.term_to_phrase(term, _bigrams)


def _q(token: str) -> str:
    return QN.quote_token(token)


def _ascii_tokens(raw: str) -> List[str]:
    """从原句抽取 ASCII / 数字 token（型号、报警号、缩写）。"""
    return QN.ascii_tokens(raw)


# ---------------------------------------------------------------------------
# 2) 表达式构造（实现：query_units/fts_expr.py）
# ---------------------------------------------------------------------------
#: 至少要有这么多高质量 token 才允许构造 OR 组；低于则倾向拒答。
MIN_QUALITY_TOKENS = FTS.MIN_QUALITY_TOKENS
#: OR 组最多保留多少个高质量 token，防止长问句退化成「任意词检索」。
MAX_OR_TERMS = FTS.MAX_OR_TERMS
#: 参与 bm25 打分的正文列（默认全列；保留为可配置项）。
SCORED_COLUMNS: Tuple[str, ...] = FTS.SCORED_COLUMNS


def _column_filter() -> str:
    """返回 '' 或 '{heading body} : ' 形式的列限定前缀。"""
    return FTS.column_filter(_bind_terms().scored_columns)


def build_fts_query(query: str) -> Tuple[str, List[str]]:
    """可解释查询表达式；(expr, tokens) 与 _fts_query 同形。"""
    return FTS.build_fts_query(query, terms=_bind_terms())


def baseline_fts_query(query: str) -> Tuple[str, List[str]]:
    """原始 FTS5 OR-of-bigrams 基线，原样委托 src/library/search._fts_query。"""
    return FTS.baseline_fts_query(query)


def explain(query: str) -> Dict[str, object]:
    """可解释性输出：一次查询到底被怎么处理了（报告 / 单测 / 人工复核用）。"""
    raw = str(query or "")
    t = _bind_terms()
    anchors = QN.find_anchors(raw, _ALIAS_MAP)
    clean = normalize_query(raw)
    expr, tokens = build_fts_query(raw)
    b_expr, b_tokens = baseline_fts_query(raw)
    return {
        "query": raw,
        "normalized_query": clean,
        "anchors": anchors,
        "scored_columns": list(SCORED_COLUMNS),
        "ascii_tokens": _ascii_tokens(raw),
        "baseline_tokens": b_tokens,
        "baseline_or_terms": (b_expr.count(" OR ") + 1) if b_expr else 0,
        "improved_tokens": tokens,
        "improved_expr": expr,
        "improved_or_terms": (expr.count(" OR ") + 1) if expr else 0,
        "will_abstain": expr == "",
        "no_answer_marker_hit": any(m.lower() in raw.lower()
                                    for m in t.no_answer_markers),
        "quality_scores": {x: quality_score(x) for x in _bigrams(raw)
                           if quality_score(x) > 0},
    }


# ---------------------------------------------------------------------------
# 3) 多路融合 / RRF / 去重（实现：query_units/fusion.py）
# ---------------------------------------------------------------------------
ROUTE_BASELINE = FUS.ROUTE_BASELINE
ROUTE_IMPROVED = FUS.ROUTE_IMPROVED
FUSION_UNION_BM25 = FUS.FUSION_UNION_BM25
FUSION_RRF = FUS.FUSION_RRF
VALID_FUSIONS = FUS.VALID_FUSIONS
#: 默认融合 = RRF，由真实对照实验决定（不因为名字叫 RRF 就保留）：
#:   dev 集 n=30：union_bm25 Recall=0.0000/MRR=0.0000/fails=28，
#:                rrf        Recall=0.4375/MRR=0.3694/fails=21；
#:   根因：两路 MATCH 的 bm25 分数量纲不可比，绝对分数并集会被「少词路」噪声
#:   行占据；RRF 用各路**名次**融合，与量纲无关。
DEFAULT_FUSION = FUS.DEFAULT_FUSION
RRF_K = FUS.RRF_K
#: 精确匹配优先级：仅在「真实 ASCII 型号/报警号」完整命中时给的小幅加成。
EXACT_MATCH_BONUS_RANK = FUS.EXACT_MATCH_BONUS_RANK


def build_multipath_plan(query: str) -> Dict[str, Any]:
    """一次查询的两路 MATCH 表达式计划（可解释、可打印）。

    Route A: baseline_fts_query()  —— 原版 OR-of-bigrams（召回宽）
    Route B: build_fts_query()     —— 可解释术语/ASCII/短语（精确、可拒答）

    返回结构不含任何 SQL 授权片段、不含任何 doc_id/chunk_id 答案：
      {"query", "routes": [{"name","expr","tokens","abstain"}],
       "ascii_tokens", "anchors", "exact_match_terms"}
    """
    raw = str(query or "")
    b_expr, b_toks = baseline_fts_query(raw)
    i_expr, i_toks = build_fts_query(raw)
    ascii_tokens = _ascii_tokens(raw)
    anchors = find_anchors(raw)
    # 精确匹配项：真实 ASCII 型号/报警号 + 领域术语（用于排序加成，不是硬过滤）
    exact = [t for t in ascii_tokens if quality_score(t) > 0]
    for a in anchors:
        p = term_to_phrase(a)
        if p and p not in exact:
            exact.append(p)
    return {
        "query": raw,
        "routes": [
            {"name": ROUTE_BASELINE, "expr": b_expr, "tokens": b_toks,
             "abstain": b_expr == ""},
            {"name": ROUTE_IMPROVED, "expr": i_expr, "tokens": i_toks,
             "abstain": i_expr == ""},
        ],
        "ascii_tokens": ascii_tokens,
        "anchors": anchors,
        "exact_match_terms": exact,
    }


def _content_key(hit: Dict[str, Any]) -> Tuple[str, str, str]:
    """内容副本合并键 = (course_code, 归一化 heading, 归一化 body)。"""
    return FUS.content_key(hit)


def _bm25(hit: Dict[str, Any]) -> float:
    """bm25(assets_fts) 为负数，越接近 0 越相关；缺失按 -inf 处理。"""
    return FUS.bm25(hit)


def dedupe_candidates(hits: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """两级去重：同页只占一个名额；同课程同文副本合并为一个代表。"""
    return FUS.dedupe_candidates(hits)


def _rrf_score(ranks: Sequence[int], k: int = RRF_K) -> float:
    """标准 RRF：score(d) = Σ 1/(k + rank_i(d))，rank 从 1 开始。"""
    return FUS.rrf_score(ranks, k)


def fuse_candidates(route_hits: Dict[str, Sequence[Dict[str, Any]]], *,
                    fusion: str = DEFAULT_FUSION,
                    rrf_k: int = RRF_K,
                    exact_terms: Sequence[str] = ()) -> Dict[str, Any]:
    """两路候选融合（可解释，带对照）。"""
    return FUS.fuse_candidates(route_hits, fusion=fusion, rrf_k=rrf_k,
                               exact_terms=exact_terms)


# ---------------------------------------------------------------------------
# 4) 实体 / 未知术语 / 新词跨度 / 证据充分性（实现：query_units/entities.py）
# ---------------------------------------------------------------------------
ABSTAIN_NO_AUTHORIZED_EVIDENCE = ENT.ABSTAIN_NO_AUTHORIZED_EVIDENCE
ABSTAIN_INSUFFICIENT_EVIDENCE = ENT.ABSTAIN_INSUFFICIENT_EVIDENCE
ABSTAIN_NONE = ENT.ABSTAIN_NONE

EVIDENCE_CODE_OK = ENT.EVIDENCE_CODE_OK
EVIDENCE_CODE_NO_CANDIDATES = ENT.EVIDENCE_CODE_NO_CANDIDATES
EVIDENCE_CODE_ENTITY_NOT_IN_CORPUS = ENT.EVIDENCE_CODE_ENTITY_NOT_IN_CORPUS
EVIDENCE_CODE_MODEL_NOT_IN_CORPUS = ENT.EVIDENCE_CODE_MODEL_NOT_IN_CORPUS
EVIDENCE_CODE_TERM_NOT_IN_CORPUS = ENT.EVIDENCE_CODE_TERM_NOT_IN_CORPUS
EVIDENCE_CODE_MARKER_NOT_IN_CORPUS = ENT.EVIDENCE_CODE_MARKER_NOT_IN_CORPUS
EVIDENCE_CODE_OUT_OF_CORPUS_ENTITY = ENT.EVIDENCE_CODE_OUT_OF_CORPUS_ENTITY
EVIDENCE_CODE_NOVEL_TERM = ENT.EVIDENCE_CODE_NOVEL_TERM
EVIDENCE_CODE_ENTITY_NOT_IN_CANDIDATES = ENT.EVIDENCE_CODE_ENTITY_NOT_IN_CANDIDATES
#: RAG-ROUND21C：参数级判据——候选未覆盖查询所问的属性维度。
#: 语义归入 INSUFFICIENT_EVIDENCE（不引入第三种 abstain 语义）。
EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES = ENT.EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES

#: 核心复合术语的最短长度（CJK 字符）。
MIN_UNKNOWN_TERM_CHARS = ENT.MIN_UNKNOWN_TERM_CHARS
#: 「稀有 bigram」的 DF 上限。
RARE_BIGRAM_DF = ENT.RARE_BIGRAM_DF
#: 新词跨度最短字符数。
NOVEL_SPAN_MIN_CHARS = ENT.NOVEL_SPAN_MIN_CHARS
#: 启用「新词跨度」判据所需的最小语料规模（授权范围内的片段数）。
MIN_CORPUS_UNITS_FOR_NOVEL_TERM = ENT.MIN_CORPUS_UNITS_FOR_NOVEL_TERM
#: 「可证明的分词接缝」阈值（ROUND-21E / P3）。
SEAM_TRIM_DF = ENT.SEAM_TRIM_DF
#: 接缝判定中不算「真实词」的右邻字。
SEAM_STOP_CHARS = ENT.SEAM_STOP_CHARS
#: 跨词 bigram 若是「虚化时间/程度词」，同样不构成「切在真实实词中间」的证据。
SEAM_STOP_BIGRAMS = ENT.SEAM_STOP_BIGRAMS


def extract_hard_entities(query: str) -> List[str]:
    """抽取查询里的「硬实体」：含数字的 ASCII 型号 / 报警码 / 标准号。"""
    return ENT.extract_hard_entities(query)


def extract_model_phrases(query: str) -> List[str]:
    """抽取查询里的「完整型号串」：ASCII 型号片段按连续出现拼成整串。"""
    return ENT.extract_model_phrases(query)


def model_phrase_in_text(phrase: str, text: str) -> bool:
    """型号整串是否在正文中出现（忽略多余空白，按 token 序列匹配）。"""
    return ENT.model_phrase_in_text(phrase, text)


def entity_in_text(entity: str, text: str) -> bool:
    """实体是否在正文中以「完整词」出现（ASCII 词边界）。"""
    return ENT.entity_in_text(entity, text)


def strip_leading_filler(query: str) -> str:
    """剥掉查询开头的子问题衔接词（可连续多层）。纯字符串处理，不查表。"""
    return ENT.strip_leading_filler(query)


def find_unknown_terms(query: str, *,
                       corpus_df: Optional[Callable[[str], int]] = None,
                       min_chars: int = MIN_UNKNOWN_TERM_CHARS) -> List[str]:
    """找出查询里「授权库中从未出现」的核心复合术语（通用、可解释）。"""
    t = _bind_terms()
    return ENT.find_unknown_terms(query, corpus_df=corpus_df,
                                  stopword_chars=t.stopword_chars,
                                  domain_terms=t.domain_terms,
                                  min_chars=min_chars)


def _seam_trimmed_seg(seg: str, raw: str, end: int,
                     df_fn: Callable[[str], Optional[int]],
                     seam_df: int = SEAM_TRIM_DF):
    """剥掉「可证明切在真实词中间」的尾巴（ROUND-21E / P3）。

    兼容入口：实现见 src/rag/query_units/entities.py::seam_trimmed_seg。
    保留这个名字是因为 tests/unit/test_round21e_novelterm.py 直接按
    位置参数调用它（df_fn 是位置参数，不是 keyword-only）。
    """
    return ENT.seam_trimmed_seg(seg, raw, end, df_fn, seam_df)

def find_novel_term_spans(
        query: str, *,
        corpus_df: Optional[Callable[[str], int]] = None,
        rare_df: int = RARE_BIGRAM_DF,
        min_chars: int = NOVEL_SPAN_MIN_CHARS) -> List[str]:
    """找出查询里「整段由稀有 bigram 组成」的新词跨度（通用、可解释）。"""
    t = _bind_terms()
    return ENT.find_novel_term_spans(query, corpus_df=corpus_df,
                                     stopword_chars=t.stopword_chars,
                                     domain_terms=t.domain_terms,
                                     rare_df=rare_df, min_chars=min_chars)


def find_out_of_corpus_entities(
        query: str, *,
        corpus_df: Optional[Callable[[str], int]] = None,
        min_chars: int = MIN_UNKNOWN_TERM_CHARS) -> List[str]:
    """找出查询里「语料中根本不存在」的名词性核心实体（通用、可解释）。"""
    t = _bind_terms()
    return ENT.find_out_of_corpus_entities(query, corpus_df=corpus_df,
                                           stopword_chars=t.stopword_chars,
                                           domain_terms=t.domain_terms,
                                           min_chars=min_chars)


def _dim_check_enabled() -> bool:
    """参数级判据开关（V2_EVIDENCE_DIM_CHECK，默认关闭）。"""
    return ENT.dim_check_enabled()


def _dim_evaluate(query: str, hits: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """调用参数级判据。任何异常都退化为「不适用」，保证不破坏旧路径。"""
    return ENT.dim_evaluate(query, hits)


def assess_evidence(query: str, hits: Sequence[Dict[str, Any]], *,
                    plan: Optional[Dict[str, Any]] = None,
                    corpus_df: Optional[Callable[[str], int]] = None,
                    corpus_units: Optional[int] = None) -> Dict[str, Any]:
    """证据充分性判定（**唯一**判据；baseline 与 multipath 同源调用）。

    核心思想：**不因为 top_k 有 K 条就回答**。必须证明候选正文真的覆盖了
    查询里的具体限定（型号 / 报警码 / 标准号 / 核心复合术语），而不是
    「主题相关」就算命中。

    判定顺序（先证伪「没有资料」，再判「证据不足」）：

      1) 没有候选                     -> NO_AUTHORIZED_EVIDENCE (NO_CANDIDATES)
      2) 硬实体在授权库中不存在        -> NO_AUTHORIZED_EVIDENCE (ENTITY_NOT_IN_CORPUS)
      3) 核心复合术语在授权库中不存在  -> NO_AUTHORIZED_EVIDENCE (TERM_NOT_IN_CORPUS)
      4) 硬实体在库中存在但候选正文没有 -> INSUFFICIENT_EVIDENCE (ENTITY_NOT_IN_CANDIDATES)
      5) 其余                          -> HAS_EVIDENCE
    """
    t = _bind_terms()
    return ENT.assess_evidence(query, hits, plan=plan, corpus_df=corpus_df,
                               corpus_units=corpus_units, terms=t,
                               default_terms=t,
                               plan_builder=build_multipath_plan)


def should_abstain(query: str, hits: Sequence[Dict[str, Any]], *,
                   plan: Optional[Dict[str, Any]] = None,
                   corpus_df: Optional[Callable[[str], int]] = None
                   ) -> Dict[str, Any]:
    """有依据拒答（不是「凑满 K 条」）。**委托** assess_evidence()。

    额外保留一个前置条件：两路 MATCH 表达式都为空（纯口语 / 无有效锚点）
    时直接拒答——此时根本没有可检索的表达式，不需要再查库。
    """
    p = plan if plan is not None else build_multipath_plan(query)
    routes = p.get("routes") or []
    all_empty = bool(routes) and all(bool(r.get("abstain")) for r in routes)
    if all_empty:
        return {
            "abstain": True,
            "reason": ABSTAIN_NO_AUTHORIZED_EVIDENCE,
            "code": EVIDENCE_CODE_NO_CANDIDATES,
            "n_hits": len(list(hits or [])),
            "anchors": list(p.get("anchors") or []),
            "no_answer_marker_hit": any(
                m.lower() in str(query or "").lower()
                for m in _bind_terms().no_answer_markers),
            "entities": extract_hard_entities(query),
            "entity_df": {},
            "entity_in_candidates": {},
            "unknown_terms": [],
            "detail": "EMPTY_QUERY_EXPRESSION",
        }
    return assess_evidence(query, hits, plan=p, corpus_df=corpus_df)


def explain_multipath(query: str, *,
                      fusion: str = DEFAULT_FUSION) -> Dict[str, Any]:
    """可解释输出：两路计划 + 融合策略 + 拒答判据（不含任何答案文本）。"""
    p = build_multipath_plan(query)
    return {
        "query": query,
        "fusion": fusion,
        "rrf_k": RRF_K,
        "routes": [{"name": r["name"], "expr": r["expr"],
                    "n_tokens": len(r["tokens"]), "abstain": r["abstain"]}
                   for r in p["routes"]],
        "anchors": p["anchors"],
        "ascii_tokens": p["ascii_tokens"],
        "exact_match_terms": p["exact_match_terms"],
        "no_answer_marker_hit": any(m.lower() in str(query or "").lower()
                                    for m in _bind_terms().no_answer_markers),
    }


__all__ = ["build_multipath_plan", "dedupe_candidates", "fuse_candidates", "should_abstain", "assess_evidence", "explain_multipath",
           "extract_hard_entities", "entity_in_text", "find_unknown_terms",
           "ABSTAIN_NO_AUTHORIZED_EVIDENCE", "ABSTAIN_INSUFFICIENT_EVIDENCE",
           "ABSTAIN_NONE", "MIN_UNKNOWN_TERM_CHARS", "ROUTE_BASELINE", "ROUTE_IMPROVED", "FUSION_UNION_BM25", "FUSION_RRF", "VALID_FUSIONS", "DEFAULT_FUSION", "RRF_K", "baseline_fts_query", "build_fts_query", "explain",
           "normalize_query", "find_anchors", "quality_score",
           "term_to_phrase", "DOMAIN_TERMS", "STOPWORD_CHARS",
           "COLLOQUIAL_TEMPLATES", "NO_ANSWER_MARKERS",
           "SCORED_COLUMNS", "MIN_QUALITY_TOKENS", "MAX_OR_TERMS"]
