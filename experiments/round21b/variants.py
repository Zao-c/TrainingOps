# -*- coding: utf-8 -*-
"""Round-21B 四组隔离实验的变体实现（**不修改 src/**）。

四组严格单变量：
  BASE: top_k=3,  原判据（= 当前 src/ 行为，验证实验框架）
  A   : top_k=10, 其余完全同 BASE                （只改 top_k）
  B   : top_k=10 + 参数级证据判据                （A 上只加参数级判据）
  C   : top_k=10 + 参数级判据 + novel-term 修复  （B 上只加 novel-term 修复）

实现原则：只 import src 的纯函数，在**本目录内**做包装；
src/rag/retrieval.py 一行不动。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.rag import retrieval as RET


# ============================================================
# 参数级证据判据（B 组新增）
# ============================================================
#: 「限定维度」词表：问的是某个具体可量化/可核对的属性。
#: 设计依据：这类问句的共同形态是「<实体> 的 <维度> 是多少/多大/什么值」，
#: 库里可能提到了实体（主题相关），但**未必给出该维度的取值**。
#: 只收**维度名词**，不收任何具体问句、评测 ID 或 doc_id。
DIMENSION_TERMS: Tuple[str, ...] = (
    '数量上限', '上限', '下限', '数量', '个数', '点数', '条数', '根数',
    '带宽', '采样率', '采样频率', '频率', '转速', '扭矩', '力矩', '转矩',
    '负载', '额定负载', '功率', '电流', '电压', '压降', '电阻', '阻值',
    '线宽', '尺寸', '直径', '半径', '厚度', '长度', '距离', '精度',
    '寿命', '周期', '时长', '课时', '学分', '权重', '占比', '比例',
    '温度', '阈值', '门限', '真空度', '压力', '流量', '容量', '维度',
    '型号', '版本', '接口数', '通道数', '轴数', '节拍', '速度',
)

#: 疑问/计量后缀：判断问句是否在问「某个值」。
_VALUE_CUES: Tuple[str, ...] = (
    '多少', '多大', '多高', '多长', '多重', '几个', '几条', '几根',
    '是多少', '是什么值', '什么值', '几兆', '几欧', '几安', '几伏',
    '上限是', '下限是', '范围是', '等于多少',
)


def extract_dimensions(query: str) -> List[str]:
    """抽取查询里的「限定维度」词（不依赖任何问句级硬编码）。"""
    q = str(query or '')
    found = []
    for term in DIMENSION_TERMS:
        if term in q and term not in found:
            found.append(term)
    # 长词优先去冗余：「数量上限」命中后不再单独记「上限」「数量」
    out = []
    for t in sorted(found, key=len, reverse=True):
        if not any(t != o and t in o for o in out):
            out.append(t)
    return out


def asks_for_value(query: str) -> bool:
    q = str(query or '')
    return any(c in q for c in _VALUE_CUES)


def _candidate_text(hits: Sequence[Dict[str, Any]]) -> str:
    return ' '.join(
        (str(h.get('heading') or '') + ' ' +
         str(h.get('body_text') or '') + ' ' +
         str(h.get('body') or '') + ' ' +
         str(h.get('title') or '')).lower()
        for h in hits)


def dimension_coverage(query: str, hits: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """检查候选正文是否覆盖查询的「限定维度」。

    只在「问值型问句」上生效（asks_for_value），避免误伤「X 是什么」这类
    概念问句 —— 这就是它拦 EtherCAT 从站数量上限、但不拦「示教器是什么」的原理。
    """
    dims = extract_dimensions(query)
    need = bool(dims) and asks_for_value(query)
    text = _candidate_text(hits)
    covered = [d for d in dims if d.lower() in text]
    missing = [d for d in dims if d not in covered]
    return {'applies': need, 'dimensions': dims, 'covered': covered,
            'missing': missing, 'pass': (not need) or bool(covered)}


# ============================================================
# novel-term 修复（C 组新增）
# ============================================================
#: 跨度长度上限：超过则判定不可靠，放弃该跨度。
#: 依据：「雷雨天巡视室外高压设备要穿什么」被判成 19 字新词 —— 长度这么长的
#: 「新词」不可能是真正的专名，必然是多个真实词被稀有 bigram 连成一片。
NOVEL_SPAN_MAX_CHARS = 6


def find_novel_term_spans_capped(
        query: str, *,
        corpus_df: Optional[Callable[[str], int]] = None,
        rare_df: int = RET.RARE_BIGRAM_DF,
        min_chars: int = RET.NOVEL_SPAN_MIN_CHARS,
        max_chars: int = NOVEL_SPAN_MAX_CHARS) -> List[str]:
    """包装 src 的 find_novel_term_spans，只加一条**长度上限**。

    单变量说明：其余逻辑（稀有 bigram 合并、段首/限定位置、首个中文语段）
    全部原样调用 src，本函数只过滤掉超长跨度。
    """
    spans = RET.find_novel_term_spans(query, corpus_df=corpus_df,
                                      rare_df=rare_df, min_chars=min_chars)
    kept, dropped = [], []
    for s in spans:
        if len(s) <= max_chars:
            kept.append(s)
        else:
            dropped.append(s)
    find_novel_term_spans_capped.last_dropped = dropped
    return kept


find_novel_term_spans_capped.last_dropped = []


# ============================================================
# 变体判据：包裹原 assess_evidence
# ============================================================
def assess_base(query, hits, *, corpus_df=None, corpus_units=None):
    """BASE/A：完全等于 src 的原判据。"""
    return RET.assess_evidence(query, hits, corpus_df=corpus_df,
                               corpus_units=corpus_units)


def assess_with_dimensions(query, hits, *, corpus_df=None, corpus_units=None):
    """B：原判据 + 参数级证据判据。

    顺序：先让原判据判「实体/术语是否存在」；若它已拒答，直接沿用；
    若它放行（HAS_EVIDENCE），再用参数级判据检查「限定维度是否被覆盖」。
    这样保证 B 相对 A 只**加**了一条判据，不改变原判据的任何分支。
    """
    base = RET.assess_evidence(query, hits, corpus_df=corpus_df,
                               corpus_units=corpus_units)
    if base.get('abstain'):
        base['dimension_check'] = {'applies': False, 'reason': 'base_abstained'}
        return base
    dc = dimension_coverage(query, hits)
    base['dimension_check'] = dc
    if dc['applies'] and not dc['pass']:
        out = dict(base)
        out['abstain'] = True
        out['reason'] = RET.ABSTAIN_INSUFFICIENT_EVIDENCE
        out['code'] = 'DIMENSION_NOT_IN_CANDIDATES'
        out['detail'] = {'missing_dimensions': dc['missing']}
        return out
    return base


def assess_with_dimensions_and_novel_fix(query, hits, *, corpus_df=None,
                                          corpus_units=None):
    """C：B + novel-term 长度上限修复。

    单变量说明：只有 novel-term 那一步换了实现（加长度上限），
    参数级判据与 B 完全一致。
    """
    # 复用 B 的流程，但用带长度上限的 novel-term 实现替换 src 的那一步。
    base = RET.assess_evidence(query, hits, corpus_df=corpus_df,
                               corpus_units=corpus_units)
    # 只有当原判据是因 NOVEL_TERM 拒答时，才用修复版重判
    if base.get('abstain') and base.get('code') == RET.EVIDENCE_CODE_NOVEL_TERM:
        dropped = []
        try:
            spans = RET.find_novel_term_spans(query, corpus_df=corpus_df)
            dropped = [s for s in spans if len(s) > NOVEL_SPAN_MAX_CHARS]
        except Exception:
            dropped = []
        if dropped:
            # 去掉超长跨度后重新判定：用 patch 方式让 src 看到过滤后的结果
            filtered = [s for s in spans if len(s) <= NOVEL_SPAN_MAX_CHARS]
            base = _assess_with_novel_override(query, hits, filtered,
                                               corpus_df=corpus_df,
                                               corpus_units=corpus_units)
            base['novel_fix'] = {'dropped': dropped, 'kept': filtered}
    dc = dimension_coverage(query, hits)
    base['dimension_check'] = dc
    if not base.get('abstain') and dc['applies'] and not dc['pass']:
        out = dict(base)
        out['abstain'] = True
        out['reason'] = RET.ABSTAIN_INSUFFICIENT_EVIDENCE
        out['code'] = 'DIMENSION_NOT_IN_CANDIDATES'
        out['detail'] = {'missing_dimensions': dc['missing']}
        return out
    return base


def _assess_with_novel_override(query, hits, filtered_spans, *, corpus_df=None,
                                corpus_units=None):
    """临时替换 src 的 find_novel_term_spans，跑一次原判据，再恢复。

    只在**本函数调用期间**替换模块属性，不落盘、不改源文件。
    """
    orig = RET.find_novel_term_spans
    try:
        RET.find_novel_term_spans = lambda q, **kw: list(filtered_spans)
        return RET.assess_evidence(query, hits, corpus_df=corpus_df,
                                   corpus_units=corpus_units)
    finally:
        RET.find_novel_term_spans = orig


#: 四组正式消融 + 一个额外对照点 A5。
#: A5 的存在原因（Lead 口径审计）：top_k=5 的现成数据能验证「top_k 从 3 到 5
#: 时误答 23->22 是否真实下降」，这是 Round 21-A 声称「误答率不随 top_k 变化」
#: 的反例检查点。A5 与 A 的唯一差异同样是 top_k。
VARIANTS = {
    'BASE': {'top_k': 3,  'assess': assess_base},
    'A5':   {'top_k': 5,  'assess': assess_base},
    'A':    {'top_k': 10, 'assess': assess_base},
    'B':    {'top_k': 10, 'assess': assess_with_dimensions},
    'C':    {'top_k': 10, 'assess': assess_with_dimensions_and_novel_fix},
}
