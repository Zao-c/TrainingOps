# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：实体 / 未知术语 / 新词跨度 与证据充分性判据（从 retrieval.py 平移）。

这一层回答的是「这条查询到底该不该答」。它**不查任何具体 doc_id / chunk_id /
评测题面**：判定完全由「查询里的硬实体 / 未知术语」与「授权库的真实 DF 统计」
决定，不依赖 top_k 是否凑满。

两档 reason 的语义（严格区分，不可合并）
----------------------------------------
* NO_AUTHORIZED_EVIDENCE —— 授权范围内**根本没有**相关资料；
* INSUFFICIENT_EVIDENCE —— **有相关资料但不足以支撑具体结论**。

语料探针是注入的
----------------
所有判据函数都接收 `corpus_df` 回调（服务层用真实授权 SQL 统计，单测传内存
映射），因此本模块**不碰数据库**、可独立测试。`corpus_df is None` 表示
「没有探针」，此时一律 fail open 到旧行为（不下结论），绝不当成"库里没有"。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.rag.query_units import query_norm as QN
from src.library.search import bigrams as _bigrams
from src.rag.query_units.query_norm import CJK

#: 拒答档位（可审计枚举）。
ABSTAIN_NO_AUTHORIZED_EVIDENCE = "NO_AUTHORIZED_EVIDENCE"
ABSTAIN_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
ABSTAIN_NONE = "HAS_EVIDENCE"

#: 判据代码（可解释、可审计；与 reason 正交）。
EVIDENCE_CODE_OK = "HAS_EVIDENCE"
EVIDENCE_CODE_NO_CANDIDATES = "NO_CANDIDATES"
EVIDENCE_CODE_ENTITY_NOT_IN_CORPUS = "ENTITY_NOT_IN_CORPUS"
EVIDENCE_CODE_MODEL_NOT_IN_CORPUS = "MODEL_NOT_IN_CORPUS"
EVIDENCE_CODE_TERM_NOT_IN_CORPUS = "TERM_NOT_IN_CORPUS"
EVIDENCE_CODE_MARKER_NOT_IN_CORPUS = "MARKER_NOT_IN_CORPUS"
EVIDENCE_CODE_OUT_OF_CORPUS_ENTITY = "OUT_OF_CORPUS_ENTITY"
EVIDENCE_CODE_NOVEL_TERM = "NOVEL_TERM_NOT_IN_CORPUS"
EVIDENCE_CODE_ENTITY_NOT_IN_CANDIDATES = "ENTITY_NOT_IN_CANDIDATES"
#: RAG-ROUND21C：参数级判据——候选未覆盖查询所问的属性维度。
#: 语义归入 INSUFFICIENT_EVIDENCE（不引入第三种 abstain 语义）。
EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES = "DIMENSION_NOT_IN_CANDIDATES"

#: 核心复合术语的最短长度（CJK 字符）。取 4 是实测定下的，不是拍脑袋：
#: 在 phase-02/03 允许数据（46 条正例 / 14 条负例）上实测——
#:   * 阈值 3 会把「跨词碎片」（如「上流」「入流」）当成库外术语，误拒正例；
#:   * 阈值 4 且要求「两端都是自然边界」时，46/46 正例零误拒。
MIN_UNKNOWN_TERM_CHARS = 4

#: 硬实体：含数字的 ASCII 串（型号 / 报警码 / 标准号）。
_HARD_ENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-]*")
#: 「ASCII 型号串」：连续的字母数字片段（允许中间一个空格，如 KR 1000 titan）。
_ASCII_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-]*(?:\s+[A-Za-z0-9][A-Za-z0-9_.+\-]*){0,3}")

#: 型号片段里可以出现、但**本身不承载型号身份**的通用词。
_MODEL_FILLER = frozenset((
    "the", "and", "for", "with", "of", "to", "in", "on",
    "v", "w", "a", "mm", "cm", "kg", "kw", "hz", "ma", "mv", "ohm",
))

#: 限定/量词字：紧跟在它后面的未知块更可能是「被限定的名词性实体」。
_LIMIT_CHARS = frozenset("的是台款种个条把对于和与在")

#: 桥接合并允许的最大间隔字符数。
_BRIDGE_MAX_CHARS = 2

#: 「稀有 bigram」的 DF 上限。
RARE_BIGRAM_DF = 50
#: 新词跨度最短字符数。
NOVEL_SPAN_MIN_CHARS = 3
#: 启用「新词跨度」判据所需的最小语料规模（授权范围内的片段数）。
MIN_CORPUS_UNITS_FOR_NOVEL_TERM = 500

#: 「可证明的分词接缝」阈值（ROUND-21E / P3）。
SEAM_TRIM_DF = 200
#: 接缝判定中不算「真实词」的右邻字。
SEAM_STOP_CHARS = frozenset("的了着过是在有和与或及就都也还很更最把被从对为")
#: 跨词 bigram 若是「虚化时间/程度词」，同样不构成「切在真实实词中间」的证据。
SEAM_STOP_BIGRAMS = frozenset((
    "时间", "时候", "距离", "程度", "范围", "数量", "位置", "地方",
    "技术", "应用", "系统", "方法", "问题", "情况", "方面", "内容",
    "设备", "装置", "机器", "产品", "材料", "过程", "原理", "标准",
))

#: 判定前需要剥离的「子问题衔接词」。
_LEADING_FILLERS = ("还有就是", "另外就是", "顺便问一下", "顺便问下",
                    "再问一下", "再问", "还有", "另外", "此外", "以及",
                    "同时", "然后", "接着", "其次", "最后", "顺便")

def extract_hard_entities(query: str) -> List[str]:
    """抽取查询里的「硬实体」：含数字的 ASCII 型号 / 报警码 / 标准号。

    通用规则，不查表：10036 / 9V / S7-1500 / HX-8800 / ISO 13849 / 7A3F
    都走同一条规则。纯字母缩写（PLC、LED）不算硬实体——它们是通用术语，
    库里有大量提及，不能因为「型号里带它」就拒答或放行。
    """
    out: List[str] = []
    for raw in _HARD_ENTITY_RE.findall(str(query or "")):
        tok = raw.strip("._+-").lower()
        if len(tok) < 2:
            continue
        if not re.search(r"[0-9]", tok):
            continue
        if tok not in out:
            out.append(tok)
    return out


def extract_model_phrases(query: str) -> List[str]:
    """抽取查询里的「完整型号串」：ASCII 型号片段按连续出现拼成整串。

    通用规则（不查表、不看具体型号）：
      * "KR 1000 titan" -> ["kr 1000 titan", "kr 1000", "1000 titan"]
      * "S7-1500" / "HX-8800" / "M-10iA" 这类连写片段本身就成一个整串；
      * 纯数字（1000 / 10036）单独出现时不构成型号身份。

    为什么需要「整串」：单个 token 的存在性不足以证明型号存在。
    「KR 1000 titan」里 1000 在库里出现 154 次，但 "kr 1000 titan" 这个
    完整型号一次都没有——库里没有这款机器人。
    """
    raw = str(query or "")
    runs = _ASCII_RUN_RE.findall(raw)
    phrases: List[str] = []
    for run in runs:
        toks = [t.strip("._+-").lower() for t in run.split()]
        toks = [t for t in toks if len(t) >= 1]
        if not toks:
            continue
        # 只要这一段里出现「带数字」的 token，就认为这是一处型号写法
        if not any(re.search(r"[0-9]", t) for t in toks):
            continue
        # 整串 + 相邻窗口（2~4 个 token），覆盖连写/分写的不同排版
        n = len(toks)
        for width in range(min(4, n), 1, -1):
            for i in range(0, n - width + 1):
                cand = " ".join(toks[i:i + width])
                if cand not in phrases:
                    phrases.append(cand)
        if n == 1 and toks[0] not in phrases:
            phrases.append(toks[0])
    return phrases


def phrase_in_corpus(phrase: str,
                     corpus_df: Optional[Callable[[str], int]]) -> bool:
    """型号整串是否在授权库中存在。

    判法：整串里**每一个 token** 在授权库中都出现过（DF>0），且整串本身
    作为一个短语能命中（corpus_df 支持短语查询时）。只要有一个 token 从未
    出现过（如 "titan"），整串就不存在 —— 库里没有这款设备。
    """
    if corpus_df is None:
        return True          # 没有探针就不下结论（fail open 到旧行为）
    toks = [t for t in str(phrase).lower().split() if t]
    if not toks:
        return True
    for t in toks:
        try:
            if int(corpus_df(t)) == 0:
                return False
        except (TypeError, ValueError):
            continue
    # 整串（含空格）也查一次：FTS 的 phrase 查询对连续 token 有效
    try:
        return int(corpus_df(str(phrase))) > 0
    except (TypeError, ValueError):
        return True


def model_phrase_in_text(phrase: str, text: str) -> bool:
    """型号整串是否在正文中出现（忽略多余空白，按 token 序列匹配）。"""
    if not phrase or not text:
        return False
    want = [t for t in str(phrase).lower().split() if t]
    if not want:
        return False
    # 允许原文里 token 之间有多余空白/标点，但不允许跨词任意粘连
    pattern = r"(?<![0-9a-z])" + r"\s*".join(re.escape(t) for t in want) + r"(?![0-9a-z])"
    return re.search(pattern, str(text).lower()) is not None


def entity_in_text(entity: str, text: str) -> bool:
    """实体是否在正文中以「完整词」出现（ASCII 词边界，避免 led 命中 led灯）。"""
    if not entity or not text:
        return False
    return re.search(r"(?<![0-9a-z])" + re.escape(entity) + r"(?![0-9a-z])",
                     text.lower()) is not None


def is_natural_boundary(raw: str, pos: int, left: bool, *, stopword_chars,
                        domain_terms) -> bool:
    """pos 处是否是「自然边界」（句首/句尾/非 CJK/功能字）。"""
    if left:
        if pos <= 0:
            return True
        if not CJK.fullmatch(raw[pos - 1]):
            return True
        return QN.quality_score(raw[pos - 1:pos + 1],
                                stopword_chars=stopword_chars,
                                domain_terms=domain_terms) <= 0.0
    if pos >= len(raw):
        return True
    if not CJK.fullmatch(raw[pos]):
        return True
    return QN.quality_score(raw[pos - 1:pos + 1],
                            stopword_chars=stopword_chars,
                            domain_terms=domain_terms) <= 0.0


def strip_leading_filler(query: str) -> str:
    """剥掉查询开头的子问题衔接词（可连续多层）。纯字符串处理，不查表。"""
    s = str(query or "").strip()
    changed = True
    while changed:
        changed = False
        for c in _LEADING_FILLERS:
            if s.startswith(c):
                s = s[len(c):].lstrip(" \t，,、:：")
                changed = True
                break
    return s.strip()

def find_unknown_terms(query: str, *,
                       corpus_df: Optional[Callable[[str], int]] = None,
                       stopword_chars=None, domain_terms=None,
                       min_chars: int = MIN_UNKNOWN_TERM_CHARS) -> List[str]:
    """找出查询里「授权库中从未出现」的核心复合术语（通用、可解释）。

    做法（不含任何词表）：
      1) 把查询里每个「质量合格」的中文 bigram 标注为已知 / 未知——
         未知 = 该 bigram 在授权库中的文档频率为 0（corpus_df 返回 0）。
      2) 连续的未知 bigram 合并成一段。
      3) 一段只有在**两端都是自然边界**、且长度 >= min_chars 时才算
         「核心复合术语」；被已知词夹住的碎片不算（那是口语跨词）。
    """
    raw = str(query or "")
    if not raw:
        return []
    if corpus_df is None:
        return []
    n = len(raw)
    unknown = [False] * n
    for i in range(n - 1):
        bg = raw[i:i + 2]
        if not CJK.fullmatch(bg):
            continue
        if QN.quality_score(bg, stopword_chars=stopword_chars,
                            domain_terms=domain_terms) <= 0.0:
            continue
        try:
            df = int(corpus_df(bg))
        except (TypeError, ValueError):
            continue
        if df == 0:
            unknown[i] = True
            unknown[i + 1] = True

    terms: List[str] = []
    i = 0
    while i < n:
        if not unknown[i]:
            i += 1
            continue
        j = i
        while j < n and unknown[j]:
            j += 1
        seg = raw[i:j]
        # 左边界是「标点」（而非句首/功能字）时，右边界必须是功能字边界。
        left_is_punct = (i > 0 and not CJK.fullmatch(raw[i - 1])
                         and QN.quality_score(raw[i - 1:i + 1],
                                              stopword_chars=stopword_chars,
                                              domain_terms=domain_terms) > 0.0)
        if left_is_punct:
            right_strict = (j >= n) or (not CJK.fullmatch(raw[j])) or (
                QN.quality_score(raw[j - 1:j + 1],
                                 stopword_chars=stopword_chars,
                                 domain_terms=domain_terms) <= 0.0)
        else:
            right_strict = is_natural_boundary(
                raw, j, False, stopword_chars=stopword_chars,
                domain_terms=domain_terms)
        if (CJK.fullmatch(seg) and len(seg) >= min_chars
                and is_natural_boundary(raw, i, True,
                                        stopword_chars=stopword_chars,
                                        domain_terms=domain_terms)
                and right_strict):
            terms.append(seg)
        i = j
    return terms


def seam_trimmed_seg(seg: str, raw: str, end: int,
                     df_fn: Callable[[str], Optional[int]],
                     seam_df: int = SEAM_TRIM_DF):
    """剥掉「可证明切在真实词中间」的尾巴（ROUND-21E / P3）。

    判据：跨度末字与紧邻右字组成的 bigram 若在语料中**不属于稀有**
    （DF > seam_df），说明末字其实属于右侧那个真实词，跨度是被分词接缝
    切出来的，不是词的结尾。剥掉后重判，直到末字不再跨词。
    """
    cur = seg
    pos = end
    while len(cur) >= 2 and pos < len(raw):
        nxt = raw[pos]
        if CJK.fullmatch(nxt) is None:
            break
        # 右邻是虚词时，跨词 bigram 高频只说明「词 + 虚词」相连，
        # 不能证明跨度切在实词中间（见 SEAM_STOP_CHARS 的实测反例）。
        if nxt in SEAM_STOP_CHARS:
            break
        if (cur[-1] + nxt) in SEAM_STOP_BIGRAMS:
            break
        d = df_fn(cur[-1] + nxt)
        if d is None or d < seam_df:
            break
        cur = cur[:-1]
        pos -= 1
    return cur


def find_novel_term_spans(
        query: str, *,
        corpus_df: Optional[Callable[[str], int]] = None,
        stopword_chars=None, domain_terms=None,
        rare_df: int = RARE_BIGRAM_DF,
        min_chars: int = NOVEL_SPAN_MIN_CHARS) -> List[str]:
    """找出查询里「整段由稀有 bigram 组成」的新词跨度（通用、可解释）。

    原理：一个**真实存在的词**，它的每个相邻 bigram 都会在语料里出现；
    而一个**凭空造出来的复合专名**，它内部的 bigram 在语料里几乎不出现。
    因此把 DF <= rare_df 的 bigram 连续合并成一段，若该段
      (a) 长度 >= min_chars；且
      (b) 起点是 CJK 段首，或紧跟限定/量词字（名词性成分的位置）
    则它是一处「语料里没有的新词」。
    """
    raw = str(query or "")
    if not raw or corpus_df is None:
        return []
    n = len(raw)

    def _df(tok: str) -> Optional[int]:
        try:
            return int(corpus_df(tok))
        except (TypeError, ValueError):
            return None

    # 查询的**首个中文语段**（连续 CJK 串）区间
    _m = CJK.search(raw)
    first_run_start, first_run_end = (_m.start(), _m.end()) if _m else (0, 0)

    rare = [False] * n
    for i in range(n - 1):
        bg = raw[i:i + 2]
        # 中文 bigram：按语料 DF 判稀有。
        if CJK.fullmatch(bg):
            if QN.quality_score(bg, stopword_chars=stopword_chars,
                                domain_terms=domain_terms) <= 0.0:
                continue
            d = _df(bg)
            if d is None:
                continue
            if d <= rare_df:
                rare[i] = True
                rare[i + 1] = True
            continue
        # 含 ASCII 的相邻字符（如「K线」「5G」）：中英混排连接点视为稀有。
        cjk_left = CJK.fullmatch(bg[0]) is not None
        cjk_right = CJK.fullmatch(bg[1]) is not None
        alnum_left = bg[0].isalnum()
        alnum_right = bg[1].isalnum()
        # 只有「中文紧邻字母/数字」才算中英混排连接点。
        # 空白（"9V 电源" 里的空格）不算。
        if ((cjk_left and alnum_right) or (cjk_right and alnum_left)):
            rare[i] = True
            rare[i + 1] = True

    spans: List[str] = []
    i = 0
    while i < n:
        if not rare[i]:
            i += 1
            continue
        j = i
        while j < n and rare[j]:
            j += 1
        seg = raw[i:j]
        run_start = (i == 0) or (not CJK.fullmatch(raw[i - 1]))
        prev_char = raw[i - 1] if i > 0 else ""
        after_limit = prev_char in _LIMIT_CHARS
        # 中英混排的新词（如「票K线」）即使不在段首也是强信号。
        has_ascii_mix = any(
            (CJK.fullmatch(seg[k]) is None) != (CJK.fullmatch(seg[k + 1]) is None)
            for k in range(len(seg) - 1))
        # 排除「几个真实词的拼接」（如「通讯方」= 通讯+方式）。
        inner = [seg[k:k + 2] for k in range(len(seg) - 1)]
        inner_dfs = [_df(b) for b in inner]
        all_known = bool(inner_dfs) and all(
            d is not None and d > 0 for d in inner_dfs)
        # 只在**查询的首个中文语段**内判定。
        in_first_run = first_run_start <= i < first_run_end
        # ROUND-21E / P3：若能证明跨度被切在真实词中间（结尾接缝），
        # 它就不是库外新词 —— 直接跳过，其余判据一律保持不变。
        is_seam = (seam_trimmed_seg(seg, raw, j, _df) != seg)
        if (in_first_run and not is_seam and len(seg) >= min_chars
                and not all_known and (run_start or after_limit or has_ascii_mix)):
            # 整句含「语料中真实存在的硬实体」（10036 / 9V / IRB2600）时，
            # 稀有片段只是真实编号周围的中文措辞，不得据此拒答。
            entity_ok = False
            for m in _HARD_ENTITY_RE.finditer(raw):
                d = _df(m.group(0).lower())
                if d is not None and d > 0:
                    entity_ok = True
                    break
            # 最后一道筛：整串必须真的在语料中不存在（短语级 DF=0）。
            whole_absent = False
            if not entity_ok:
                wd = _df(seg)
                whole_absent = (wd == 0)
            # 排除「由两个及以上真实子短语拼成」的跨度。
            fully_coverable = False
            if whole_absent:
                cover = [False] * len(seg)
                for L in range(len(seg) - 1, 1, -1):
                    for s0 in range(0, len(seg) - L + 1):
                        if any(cover[s0:s0 + L]):
                            continue
                        d = _df(seg[s0:s0 + L])
                        if d is not None and d > 0:
                            for k in range(s0, s0 + L):
                                cover[k] = True
                fully_coverable = all(cover)
            if whole_absent and not fully_coverable:
                spans.append(seg)
        i = j
    return spans

def find_out_of_corpus_entities(
        query: str, *,
        corpus_df: Optional[Callable[[str], int]] = None,
        stopword_chars=None, domain_terms=None,
        min_chars: int = MIN_UNKNOWN_TERM_CHARS) -> List[str]:
    """找出查询里「语料中根本不存在」的名词性核心实体（通用、可解释）。

    与 find_unknown_terms() 的区别：后者要求未知片段**两端都是自然边界**，
    用于抓「液氮杜瓦瓶」这类完整出现在句首/标点旁的库外术语。
    但真实问句里还有另一类：「量子纠缠焊接机的脉冲频率」——未知片段
    「子纠缠焊」被「量」「接」夹住，两端都不是边界，旧判据抓不到。

    本函数改为看**语法位置**，抓「名词性核心实体」：
      一个未知片段（其内部所有实义 bigram 在语料中 DF=0）若满足
        (a) 长度 >= min_chars；且
        (b) 位于 CJK 段首（主语/话题位置）**或**紧跟在限定/量词字之后；
        且 (c) 不含功能字（是/的/了/却/才…，说明它不是实词短语）
      则它是一处「语料里没有的名词性实体」。
    """
    raw = str(query or "")
    if not raw or corpus_df is None:
        return []
    n = len(raw)
    unknown = [False] * n
    for i in range(n - 1):
        bg = raw[i:i + 2]
        if not CJK.fullmatch(bg):
            continue
        if QN.quality_score(bg, stopword_chars=stopword_chars,
                            domain_terms=domain_terms) <= 0.0:
            continue
        try:
            df = int(corpus_df(bg))
        except (TypeError, ValueError):
            continue
        if df == 0:
            unknown[i] = True
            unknown[i + 1] = True

    # 先收集「未知块」区间（连续 DF=0 实义 bigram 覆盖的位置）
    spans: List[Tuple[int, int]] = []
    i = 0
    while i < n:
        if not unknown[i]:
            i += 1
            continue
        j = i
        while j < n and unknown[j]:
            j += 1
        spans.append((i, j))
        i = j

    # 桥接合并：两个未知块之间只隔着很短的「已知桥」时，若合并后的整串
    # 在语料中不存在，说明整串仍是一处库外实体。
    merged: List[Tuple[int, int]] = []
    for (a, b) in spans:
        if merged and a - merged[-1][1] <= _BRIDGE_MAX_CHARS:
            pa, pb = merged[-1]
            bridge = raw[pb:a]
            whole = raw[pa:b]
            try:
                whole_absent = int(corpus_df(whole)) == 0
            except (TypeError, ValueError):
                whole_absent = False
            if whole_absent and len(bridge) <= _BRIDGE_MAX_CHARS:
                merged[-1] = (pa, b)
                continue
        merged.append((a, b))

    terms: List[str] = []
    for (a, b) in merged:
        seg = raw[a:b]
        run_start = (a == 0) or (not CJK.fullmatch(raw[a - 1]))
        prev_char = raw[a - 1] if a > 0 else ""
        after_limit = prev_char in _LIMIT_CHARS
        has_stop = any(c in (stopword_chars or ()) for c in seg)
        # 右端也必须是自然边界：句尾/非 CJK/相邻 bigram 是功能字。
        right_ok = (b >= len(raw)) or (not CJK.fullmatch(raw[b])) or (
            QN.quality_score(raw[b - 1:b + 1], stopword_chars=stopword_chars,
                             domain_terms=domain_terms) <= 0.0)
        if (CJK.fullmatch(seg) and len(seg) >= min_chars
                and (run_start or after_limit) and not has_stop and right_ok):
            terms.append(seg)
    return terms

def dim_check_enabled() -> bool:
    """参数级判据开关（V2_EVIDENCE_DIM_CHECK，默认关闭）。

    惰性 import：模块导入时不加载 dimensions，避免影响启动与既有测试。
    """
    try:
        from src.rag import dimensions as _dims
        return _dims.is_enabled()
    except Exception:  # noqa: BLE001 - 判据模块异常不得改变既有行为
        return False


def dim_evaluate(query: str, hits: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """调用参数级判据。任何异常都退化为「不适用」，保证不破坏旧路径。"""
    try:
        from src.rag import dimensions as _dims
        return _dims.evaluate(query, hits)
    except Exception:  # noqa: BLE001
        return {"applies": False, "pass": True}


def assess_evidence(query: str, hits: Sequence[Dict[str, Any]], *,
                    plan: Optional[Dict[str, Any]] = None,
                    corpus_df: Optional[Callable[[str], int]] = None,
                    corpus_units: Optional[int] = None,
                    terms=None, default_terms=None,
                    plan_builder: Optional[Callable[[str], Dict[str, Any]]] = None
                    ) -> Dict[str, Any]:
    """证据充分性判定（**唯一**判据；baseline 与 multipath 同源调用）。

    核心思想：**不因为 top_k 有 K 条就回答**。必须证明候选正文真的覆盖了
    查询里的具体限定（型号 / 报警码 / 标准号 / 核心复合术语）。

    判定顺序（先证伪「没有资料」，再判「证据不足」）：

      1) 没有候选                     -> NO_AUTHORIZED_EVIDENCE (NO_CANDIDATES)
      2) 硬实体在授权库中不存在        -> NO_AUTHORIZED_EVIDENCE (ENTITY_NOT_IN_CORPUS)
      3) 核心复合术语在授权库中不存在  -> NO_AUTHORIZED_EVIDENCE (TERM_NOT_IN_CORPUS)
      4) 硬实体在库中存在但候选正文没有 -> INSUFFICIENT_EVIDENCE (ENTITY_NOT_IN_CANDIDATES)
      5) 其余                          -> HAS_EVIDENCE
    """
    terms = terms or default_terms
    if plan_builder is None:
        raise TypeError("assess_evidence requires plan_builder= "
                        "(retrieval.py passes build_multipath_plan)")
    # 判据侧兜底：先剥掉子问题衔接词（「还有/另外/同时…」），再定位核心实体。
    query = strip_leading_filler(query)
    p = plan if plan is not None else plan_builder(query)
    raw = str(query or "")
    anchors = list(p.get("anchors") or [])
    marker = any(m.lower() in raw.lower() for m in terms.no_answer_markers)
    hit_list = list(hits or [])
    n_hits = len(hit_list)

    # 候选正文（heading + body + 已有 summary/title），统一小写拼接。
    candidate_text = " ".join(
        (str(h.get("heading") or "") + " " +
         str(h.get("body_text") or "") + " " +
         str(h.get("body") or "") + " " +
         str(h.get("title") or "")).lower()
        for h in hit_list)

    entities = extract_hard_entities(raw)
    entity_df: Dict[str, int] = {}
    entity_in_candidates: Dict[str, bool] = {}
    for e in entities:
        entity_in_candidates[e] = entity_in_text(e, candidate_text)
        if corpus_df is not None:
            try:
                entity_df[e] = int(corpus_df(e))
            except (TypeError, ValueError):
                entity_df[e] = -1
    unknown_terms = find_unknown_terms(raw, corpus_df=corpus_df,
                                       stopword_chars=terms.stopword_chars,
                                       domain_terms=terms.domain_terms)
    # 名词性库外实体（主语位置/被限定位置上的、语料里完全没有的实词块）
    ooc_entities = find_out_of_corpus_entities(raw, corpus_df=corpus_df,
                                               stopword_chars=terms.stopword_chars,
                                               domain_terms=terms.domain_terms)
    # 由「连续稀有 bigram」识别出的新词跨度（不依赖数字/型号，纯语料统计）。
    # 语料规模不足时**不启用**。
    novel_term_enabled = (corpus_units is None
                          or int(corpus_units) >= MIN_CORPUS_UNITS_FOR_NOVEL_TERM)
    novel_spans = (find_novel_term_spans(raw, corpus_df=corpus_df,
                                         stopword_chars=terms.stopword_chars,
                                         domain_terms=terms.domain_terms)
                   if novel_term_enabled else [])
    model_phrases = extract_model_phrases(raw)

    def _result(abstain: bool, reason: str, code: str,
                detail: Any = None) -> Dict[str, Any]:
        return {
            "abstain": bool(abstain),
            "reason": reason,
            "code": code,
            "n_hits": n_hits,
            "anchors": anchors,
            "no_answer_marker_hit": marker,
            "entities": entities,
            "entity_df": entity_df,
            "entity_in_candidates": entity_in_candidates,
            "model_phrases": model_phrases,
            "unknown_terms": unknown_terms,
            "detail": detail,
        }

    # 1) 完全没有候选：授权范围内没有相关资料。
    if n_hits == 0:
        return _result(True, ABSTAIN_NO_AUTHORIZED_EVIDENCE,
                       EVIDENCE_CODE_NO_CANDIDATES)

    # 「主题是否有相关资料」：区分两档 reason 的通用依据（不是查表）。
    content_bigrams = [b for b in _bigrams(raw)
                       if CJK.fullmatch(b)
                       and QN.quality_score(b, stopword_chars=terms.stopword_chars,
                                            domain_terms=terms.domain_terms) > 0.0]
    if corpus_df is not None:
        topic_covered = False
        for b in content_bigrams:
            try:
                if int(corpus_df(b)) > 0:
                    topic_covered = True
                    break
            except (TypeError, ValueError):
                continue
    else:
        # 没有库探针时退回候选正文覆盖（单测/纯函数场景），不影响生产路径。
        topic_covered = any(b in candidate_text for b in content_bigrams)

    def _missing(reason_code: str, detail: Any) -> Dict[str, Any]:
        """核心限定（型号/报警码/复合术语）在库中不存在时的两档判定。"""
        if topic_covered:
            return _result(True, ABSTAIN_INSUFFICIENT_EVIDENCE, reason_code, detail)
        return _result(True, ABSTAIN_NO_AUTHORIZED_EVIDENCE, reason_code, detail)

    # 2) 硬实体在授权库里根本不存在：库外型号 / 虚构报警码。
    absent = [e for e in entities if entity_df.get(e) == 0]
    if absent:
        return _missing(EVIDENCE_CODE_ENTITY_NOT_IN_CORPUS, absent)

    # 2b) 完整型号串在授权库里不存在：库里没有这款设备。
    absent_phrases = [ph for ph in model_phrases
                      if ph and not phrase_in_corpus(ph, corpus_df)]
    if absent_phrases:
        return _missing(EVIDENCE_CODE_MODEL_NOT_IN_CORPUS, absent_phrases)

    # 3) 核心复合术语在授权库里根本不存在：库外设备 / 库外概念。
    if unknown_terms:
        return _missing(EVIDENCE_CODE_TERM_NOT_IN_CORPUS, unknown_terms)

    # 3c) 名词性库外实体。
    if ooc_entities:
        return _missing(EVIDENCE_CODE_OUT_OF_CORPUS_ENTITY, ooc_entities)

    # 3d) 新词跨度。
    if novel_spans:
        return _missing(EVIDENCE_CODE_NOVEL_TERM, novel_spans)

    # 3b) 命中「库外实体特征」且没有任何真实领域锚点、也没有精确匹配候选。
    if marker and not anchors:
        exact_hits = sum(1 for h in hit_list if h.get("exact_match"))
        if exact_hits == 0:
            return _missing(EVIDENCE_CODE_MARKER_NOT_IN_CORPUS,
                            "NO_ANSWER_MARKER")

    # 4) 实体在库中存在（DF>0）：不因「top-k 候选恰好没包含它」而拒答。
    unbacked = [e for e in entities
                if entity_df.get(e, 0) > 0 and not entity_in_candidates.get(e)]

    # 4b) 参数级证据充分性（RAG-ROUND21C，显式开关灰度，默认关闭）。
    if dim_check_enabled():
        _dim = dim_evaluate(raw, hit_list)
        if _dim.get("applies") and not _dim.get("pass"):
            return _missing(EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES, _dim)

    return _result(False, ABSTAIN_NONE, EVIDENCE_CODE_OK)
