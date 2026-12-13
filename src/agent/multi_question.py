# -*- coding: utf-8 -*-
"""多问句识别与拆分（RAG-MULTI-QUESTION-20）。

设计目标
--------
学生一句话里可能问多个独立问题。原实现把整句当一个 query 送进 RAG，
只要有一个子问题缺证据，Round 19 的 assess_evidence 就判整句拒答，
导致「有答案的子问题也被拖死」。

本模块只做**纯文本拆分**，不碰检索、不碰授权、不碰判据：
  * 输入一句话，输出 N 个子问题（N>=1）；
  * **单问题必须原样返回 1 个子问题**（这是零回归的硬要求）；
  * 不负责检索/判定——由 nodes.py 对每个子问题独立调用现有 RAG 服务。

拆分规则（保守优先：宁可少拆，不可错拆）
--------------------------------------
1) **问号是最强信号**：中文「？」与英文「?」都算。按问号切分后，
   只有切出 >=2 段且每段都像独立问题时才拆。
2) **过短片段回并**：切出来的片段若太短（< MIN_PART_CHARS 字），
   视为上一段的补充，回并进上一段。避免把
   「9V 电源点亮 LED 压降按多少算」这类完整问题切碎。
3) **「分别/各」型枚举不拆**：整句是一个问题（问的是「分别是什么」），
   拆开反而丢失语义。检测到枚举标记时保持 1 段。
4) **连接词引导**：分号/句号后以「还有/另外/以及/顺便」开头的片段，
   视为新的独立问题（即使前一段没有问号）。
5) **上限保护**：最多拆 MAX_PARTS 段，超出部分并入最后一段，
   避免病态输入产生几十段检索（每段都是一次真实检索）。

不做什么（边界）
---------------
* 不做指代消解（「那二极管呢？」不自动补主语）——这需要多轮上下文，
  本轮范围外；由调用方保证传入的是完整问句。
* 不做语义理解，只做可解释的标点/连接词规则。

纪律
----
* 不含任何具体问句、评测 ID、doc_id 常量。
* 纯函数，无 I/O，可独立单测。
"""
from __future__ import annotations

import re
from typing import List

#: 视为问号的分隔符（中英文）。
QUESTION_MARKS = "?？"

#: 切出的片段短于该字符数时回并到上一段。
#: 依据：中文实义问题最短也需 4 字以上（如「示教器是什么」6 字）；
#: 低于 4 字的片段几乎都是被标点切碎的残片。
MIN_PART_CHARS = 4

#: 最多拆分段数。每段都要独立检索 + 独立判证据，段数过多会放大延迟，
#: 也可能把一段长问句切成无意义的碎片。
MAX_PARTS = 6

#: 句末标点（问号之外，可用于识别「陈述句 + 新问题」的边界）。
_SENTENCE_ENDS = "。;；!！"

#: 连接词：出现在片段开头时，说明这是一个新的独立问题。
#: 只收「通用转折/追加」功能词，不含任何具体学科术语。
CONNECTORS = ("还有", "另外", "以及", "顺便", "再问", "然后", "接着",
              "其次", "最后", "此外", "同时")

#: 枚举标记：段内命中时该段视为「一个问题」。
#: 「分别/各自/各/都」问的是「各自是什么」，**段内**拆开会丢语义。
#: 注意：这是**逐段**判断，不再「整句含枚举就整体不拆」——
#: 真实反例：「用万用表怎么区分双向晶闸管的门极和主端子，另外双向可控硅的
#: 四种触发方式分别落在哪个象限？」是两个问题，第二个含「分别」不应阻止拆分。
ENUM_MARKERS = ("分别", "各自", "各是", "都有哪些", "各自是什么")

#: 片段首尾需要剥掉的标点/空白。
_TRIM_CHARS = " \t\r\n，,、。;；:：!！?？"

#: 中文分句标点：连接词紧跟在它们之后时，才是**子问题边界**。
#: 依据（真实评测集 48 条实测）：学生自然提问形态是
#: 「A 是什么，另外 B 呢，还有就是 C 呢？」——整句只有末尾一个问号，
#: 中间用「，+连接词」分隔。按问号切只能切出 1 段（实测 0/48）。
CLAUSE_PUNCT = "，,、;；。.!！?？"

#: 连接词前缀（可能带口语填充），用于识别「逗号后新问题」的起点。
#: 只收通用转折/追加功能词，不含任何学科术语。
CONNECTOR_PREFIXES = ("还有就是", "另外就是", "顺便问一下", "顺便问下",
                      "再问一下", "然后就是")


#: 需要从子问题**开头**剥离的连接词（按长度降序匹配，避免「还有」吃掉「还有就是」）。
#: 为什么必须剥离：这些词是上一句的衔接词，不属于本子问题的语义内容。
#: 保留它们会改变子问题的首段位置，进而影响 Round 19 判据对「核心实体」的定位——
#: 真实 P0 越权：「还有反重力推进器的功率是多少」被判为有依据（n=3），
#: 而「反重力推进器的功率是多少」正确拒答（n=0）。
_LEADING_CONNECTORS = ("还有就是", "另外就是", "顺便问一下", "顺便问下",
                       "再问一下", "再问", "还有", "另外", "此外", "以及",
                       "同时", "然后", "接着", "其次", "最后", "顺便")


def _strip_leading_connector(part: str) -> str:
    """剥掉子问题开头的连接词（可连续多层，如「还有就是」）。"""
    s = str(part or "").strip()
    changed = True
    while changed:
        changed = False
        for c in _LEADING_CONNECTORS:
            if s.startswith(c):
                s = s[len(c):].lstrip(" \t，,、:：")
                changed = True
                break
    return s.strip()


def _clean(part: str) -> str:
    """剥掉首尾标点空白 + 前置连接词，返回可读片段（保留句内问号）。"""
    return _strip_leading_connector(
        str(part or "").strip().strip(_TRIM_CHARS).strip())


def _has_enum_marker(text: str) -> bool:
    return any(m in text for m in ENUM_MARKERS)


def _split_on_connectors(text: str) -> List[str]:
    """按「分句标点 + 连接词」切分子问题（真实学生自然问法的核心形态）。

    做法：扫描每个连接词出现的位置，若它**前面紧邻**（允许少量空白/口语字）
    一个分句标点，则在该连接词处切分，且连接词归属**后一段**。

    为什么必须支持这个形态：
      真实评测集 48 条**全部**是「…，另外…，还有…？」这种写法，
      整句只有末尾一个问号。只按问号切 -> 0/48 能拆出来。

    为什么要求「前面有分句标点」：
      避免误切句内的「同时」「还有」等词。例如「同时具备两种功能」里的
      「同时」前面没有分句标点，不会被当作边界。
    """
    # 先展开带口语填充的连接词前缀（如「顺便问一下」），让边界更靠前
    normalized = text
    for pref in CONNECTOR_PREFIXES:
        if pref in normalized:
            base = pref
            for c in CONNECTORS:
                if pref.startswith(c) or pref.endswith(c):
                    base = c
                    break
            normalized = normalized.replace(pref, base)

    # 找出所有「连接词」候选位置
    cuts: List[int] = []
    for conn in sorted(CONNECTORS, key=len, reverse=True):
        start = 0
        while True:
            i = normalized.find(conn, start)
            if i < 0:
                break
            start = i + len(conn)
            if i == 0:
                continue
            # 连接词前面（跳过空白）必须是分句标点，才算子问题边界
            j = i - 1
            while j >= 0 and normalized[j] in " \t":
                j -= 1
            if j >= 0 and normalized[j] in CLAUSE_PUNCT:
                cuts.append(i)
    if not cuts:
        return [text]

    cuts = sorted(set(cuts))
    parts: List[str] = []
    prev = 0
    for c in cuts:
        parts.append(normalized[prev:c])
        prev = c
    parts.append(normalized[prev:])
    return [_clean(p) for p in parts if _clean(p)] or [text]


def _split_on_question_marks(text: str) -> List[str]:
    """按问号切分，问号保留在所属片段末尾。"""
    parts: List[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in QUESTION_MARKS:
            parts.append(buf)
            buf = ""
    if buf.strip():
        parts.append(buf)
    return parts


def _merge_short_parts(parts: List[str]) -> List[str]:
    """把过短的片段回并到前一段（避免切碎一个完整问题）。"""
    merged: List[str] = []
    for p in parts:
        body = _clean(p)
        if not body:
            continue
        if merged and len(body) < MIN_PART_CHARS:
            merged[-1] = merged[-1].rstrip() + body
        else:
            merged.append(p)
    return merged


def split_questions(text: str, *, max_parts: int = MAX_PARTS) -> List[str]:
    """把一句话拆成 N 个独立子问题（N>=1）。

    返回的每个元素都是**可直接送进检索**的完整问句字符串。
    单问题原样返回长度为 1 的列表 —— 调用方据此走原路径，保证零回归。

    参数
    ----
    text : 用户原始输入
    max_parts : 最多拆分段数（超出部分并入最后一段）
    """
    raw = str(text or "").strip()
    if not raw:
        return [""]

    # 规则 1（优先）：按「分句标点 + 连接词」切分。
    # 这是中文学生自然提问的**主要**形态（真实评测集 48/48 条都是这种），
    # 优先级高于问号：因为整句往往只有末尾一个问号。
    parts = _split_on_connectors(raw)
    if len(parts) <= 1:
        # 规则 2：没有连接词边界时，退回按问号切分。
        parts = _split_on_question_marks(raw)
    if len(parts) <= 1:
        # 规则 3：仍无线索时，看「句末标点 + 连接词」的第二问题。
        alt = _split_on_sentence_end_with_connector(raw)
        parts = alt if len(alt) > 1 else [raw]
    if len(parts) <= 1:
        return [raw]

    # 规则 4：过短片段回并（避免把「9V 电源点亮 LED 压降按多少算」切碎）
    parts = _merge_short_parts(parts)
    cleaned = [_clean(p) for p in parts]
    cleaned = [p for p in cleaned if p]

    # 规则 5：**仅在无连接词边界时**才考虑枚举合并。
    #
    # 为什么不再「后一段含枚举词就并回前一段」：
    #   真实评测集反例（标注为 2 个子问题）：
    #     「用万用表怎么区分双向晶闸管的门极和主端子，另外双向可控硅的四种
    #      触发方式分别落在哪个象限？」
    #   第二段的「分别」是它**自己内部**的枚举（「分别落在哪个象限」），
    #   不是对第一段的补充。按旧规则会被并回成 1 段，导致 6/48 拆不出。
    #
    # 现在的判据：只有该段**不是由连接词切出来的**（即没有「，另外/，还有」
    # 这类显式边界），才认为枚举词是在补充前一段（「A 有哪几种，分别是什么」）。
    # 注意：这里不能用「段首是否以连接词开头」判断——_clean() 已把前置连接词
    # 剥掉了，剥完就看不出来源。改为判断「是否由连接词边界切出来的」：
    # 连接词切分会产生 >=2 段，且原文里在分句标点后确实出现过连接词。
    has_connector_boundary = len(cleaned) > 1 and _split_on_connectors(raw) != [raw]
    if len(cleaned) > 1 and not has_connector_boundary:
        merged: List[str] = [cleaned[0]]
        for nxt in cleaned[1:]:
            if _has_enum_marker(nxt) and not _has_enum_marker(merged[-1]):
                merged[-1] = merged[-1] + "，" + nxt
            else:
                merged.append(nxt)
        cleaned = merged

    if len(cleaned) <= 1:
        return [raw]

    # 规则 6：上限保护
    if len(cleaned) > max_parts:
        head = cleaned[:max_parts - 1]
        tail = "，".join(cleaned[max_parts - 1:])
        cleaned = head + [tail]
    return cleaned


def _split_on_sentence_end_with_connector(text: str) -> List[str]:
    """无问号时：按「句末标点 + 连接词」识别第二个问题。

    例如「示教器是什么。还有急停按钮的作用呢。」这种陈述式连问。
    只有连接词紧跟句末标点时才拆，避免误切普通长句。
    """
    parts: List[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in _SENTENCE_ENDS:
            parts.append(buf)
            buf = ""
    if buf.strip():
        parts.append(buf)
    if len(parts) <= 1:
        return [text]
    merged: List[str] = []
    for p in parts:
        body = _clean(p)
        if not body:
            continue
        starts_with_connector = any(body.startswith(c) for c in CONNECTORS)
        if merged and not starts_with_connector:
            merged[-1] = merged[-1].rstrip() + body
        else:
            merged.append(p)
    if len(merged) <= 1:
        return [text]
    return [_clean(p) for p in merged if _clean(p)] or [text]


def is_multi_question(text: str) -> bool:
    """该输入是否会被拆成多个子问题（供调用方快速分流）。"""
    return len(split_questions(text)) > 1


__all__ = ["split_questions", "is_multi_question", "CONNECTORS",
           "ENUM_MARKERS", "MIN_PART_CHARS", "MAX_PARTS", "QUESTION_MARKS"]
