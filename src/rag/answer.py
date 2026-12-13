# -*- coding: utf-8 -*-
"""RAG-ANSWER-TRUST-05（Round 21-E）抽取式答案生成器。

**零 LLM**：全部纯规则。设计前提是一条实测事实——

  问「时序电路分析要写出哪几种方程」时，检索返回的 citation.context_text
  里本来就有「① 时钟方程 ② 输出方程 ③ 驱动方程」；答案是**组装层丢掉的**，
  不是数据层没有的。所以本模块只做一件事：
  把已在授权证据正文里的答案句**抽出来、排序、还原结构**，并逐条挂回
  chunk_id，绝不生成证据以外的新事实。

三级输出（对应 gates 第 6 节的分级）：

  * L0_CITATION_ONLY —— 只给出处。默认行为，与改造前逐字节一致。
  * L2_GROUNDED_CORRECT —— 有明确证据支撑的答案正文 + 逐条引用。
  * L3_GAP_ABSTAIN —— 证据存在但**缺关键属性**（如库内无「LM317 最大输出
    电流」），明确说明缺什么，而不是拿相邻内容充数。

为什么必须有 L3：实测「EtherCAT 从站数量上限」「LM317 最大输出电流」在真实库
里 **0 命中**（「最大输出电流」「从站数量」全库无匹配），但检索仍会返回 3 条
主题沾边的句子且 resolved=True。若生成器不做属性校验，就会把
「半导体多子少子」「半波整流计算」当成答案输出 —— 这正是 gates 里
L4_UNSUPPORTED_CERTAIN（最严重）的来源。本模块的立场是：
**属性缺失 = 缺口，宁可 L3 也不要 L4。**

关键约束
--------
1. 句子里出现的每个数值/单位都必须能在**该句所属的原文**里逐字找到；
   找不到就整句丢弃，绝不改数、不换单位、不四舍五入。
2. 每条结论都带 chunk_id；support_check 校验「结论文本确实来自该 chunk 的
   context_text」，不通过则整条结论降级。
3. 任何输入异常都回退到 CITATION_ONLY，绝不抛异常打断主链路。
4. 源码刻意不含反斜杠转义（正则全部用字符类表达），避免跨语言复制时的转义事故。
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 开关
# ---------------------------------------------------------------------------
MODE_CITATION_ONLY = "citation_only"
MODE_GROUNDED = "grounded"
VALID_ANSWER_MODES = (MODE_CITATION_ONLY, MODE_GROUNDED)
ENV_ANSWER_MODE = "V2_RAG_ANSWER_MODE"
DEFAULT_ANSWER_MODE = MODE_CITATION_ONLY

LEVEL_CITATION_ONLY = "L0_CITATION_ONLY"
LEVEL_PARTIAL = "L1_PARTIAL"
LEVEL_GROUNDED = "L2_GROUNDED_CORRECT"
LEVEL_GAP_ABSTAIN = "L3_GAP_ABSTAIN"

#: 单句最长保留字符数（超出按分句符再切，避免一条结论吞掉整页）。
MAX_SENTENCE_CHARS = 160
#: 一次答案最多抽多少条结论（控制上下文与可读性）。
MAX_CLAIMS = 6
#: support_check 要求的最小连续字符数（避免「的」「是」偶然重合算支持）。
MIN_SUPPORT_CHARS = 6
#: 句级最小相关度（问句实义字符的覆盖率，0..1）。
#: 低于此值的句子不进候选：防止「是多少」这类疑问词偶然重叠，
#: 或一两个常见字重合，把完全无关的句子排进答案。
MIN_RELEVANCE_SCORE = 0.34

#: 句末停顿符：中文句号/叹号/问号/分号 + ASCII 对应 + 换行。
_SENT_BREAKS = frozenset("。！？；!?;")
#: 分句符（逗号/顿号/冒号也切，用于把长句拆成可独立的短语）。
_CLAUSE_BREAKS = frozenset("，,、。；;：:")

#: 枚举序号：①②③ / ⑴⑵ / （1）/ (1) / 1、 / 1. / 1）
_ENUM_MARKERS = re.compile(
    "(?:[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]"
    "|[⑴⑵⑶⑷⑸⑹⑺⑻⑼⑽⑾⑿⒀⒁⒂]"
    "|[(（][ 　]*[1-9一二三四五六七八九十][ 　]*[)）]"
    "|(?<![0-9.])[1-9][ 　]*[、.)）])")

#: 提问里的「属性/参数词」——库里没有这些词就意味着属性级缺口。
_ATTRIBUTE_TERMS = (
    "最大输出电流", "最小输出电流", "输出电流", "输入电流", "电流",
    "最大输出电压", "输出电压", "电压", "压降", "功率", "效率", "额定值",
    "上限", "下限", "范围", "数量", "个数", "型号", "参数", "规格",
    "精度", "速度", "温度", "尺寸", "阻值", "寿命", "带宽", "采样率",
    # D02-B：实测漏拦的错误放行，都是**属性问句但属性词不在表里**，
    # 于是 detect_gap 的判据 2/3 都不触发，把相邻主题句当答案放行。
    # 这些是真实工程/教学参数名（不是题面别名）：
    "开关频率", "频率", "周期", "节拍", "B值", "b值", "B 值", "b 值",
    "带宽", "分辨率",
    "扭矩", "转矩", "转速", "加速度", "负载", "电流值", "电压值",
    "工位数", "课时", "学分", "分值", "占比", "比例", "重量", "容量",
    "真空度", "接地电阻", "绝缘电阻", "ISBN", "编号", "版本号",
)

#: 属性维度 -> 可接受的数值单位。用于「问电流不能拿电流以外的值来答」。
#: 顺序有意义：先匹配更长的属性词（「最大输出电流」优先于「电流」）。
#: 这是 E-G4 / E-G10 的机器保证：问「从站数量上限」时，「0.35A」这种
#: 电流值必须被拒绝，而不是被当成答案。
_DOMAIN_UNITS = (
    ("输出电流", frozenset(("A", "mA"))),
    ("输入电流", frozenset(("A", "mA"))),
    ("电流", frozenset(("A", "mA"))),
    ("输出电压", frozenset(("V", "mV", "kV"))),
    ("电压", frozenset(("V", "mV", "kV"))),
    ("压降", frozenset(("V", "mV", "kV"))),
    ("功率", frozenset(("W", "kW"))),
    ("效率", frozenset(("%",))),
    ("带宽", frozenset(("Hz", "kHz", "MHz", "bps", "Mbps"))),
    ("采样率", frozenset(("Hz", "kHz", "MHz", "s", "ms"))),
    ("温度", frozenset(("℃", "°C"))),
    ("阻值", frozenset(("Ω", "kΩ", "MΩ"))),
    ("数量", frozenset(("个", "条", "位", "种", "台", "路", "次", "倍"))),
    ("个数", frozenset(("个", "条", "位", "种", "台", "路", "次", "倍"))),
    ("尺寸", frozenset(("mm", "cm", "km", "m"))),
    ("速度", frozenset(("mm", "cm", "km", "m", "s", "min", "h"))),
    ("寿命", frozenset(("h", "次", "个"))),
    # D02-B：补齐实测出现的属性维度（否则 _domain_units_for 返回 None，
    # 判据 3「属性数值同域」整条失效）。
    ("开关频率", frozenset(("Hz", "kHz", "MHz"))),
    ("频率", frozenset(("Hz", "kHz", "MHz"))),
    ("周期", frozenset(("s", "ms", "min", "h"))),
    ("节拍", frozenset(("s", "ms", "min"))),
    ("转速", frozenset(("rpm", "r/min", "rad/s"))),
    ("扭矩", frozenset(("N·m", "Nm", "N.m", "kgf·m"))),
    ("转矩", frozenset(("N·m", "Nm", "N.m", "kgf·m"))),
    ("分辨率", frozenset(("bit", "位", "mm", "μm"))),
    ("工位数", frozenset(("个", "位"))),
    ("课时", frozenset(("学时", "课时", "节", "周"))),
    ("分值", frozenset(("分", "%"))),
    ("占比", frozenset(("%",))),
)
#: 属性问句的典型句式（判断「问的是某个具体参数值」）。
_ATTRIBUTE_ASK = re.compile(
    "(最大|最小|最高|最低|上限|下限|多少|是多[少大]|几[个条种位]|范围|额定)")

#: 数值+单位（中文单位与常见符号）。只用于**校验**，绝不用于生成。
_NUMERIC = re.compile(
    "(?<![0-9.])([0-9]+(?:[.][0-9]+)?)[ 　]*"
    "(mA|A|mV|V|kV|kW|W|kΩ|MΩ|Ω|kHz|MHz|Hz|ms|min|mm|cm|km|m|s|h|"
    "℃|°C|%|个|条|位|种|路|台|次|倍|米|安|伏|瓦|欧)")
#: 型号 / 英文标识符（LM317、EtherCAT、S7-1500、IRB2600…）。
_MODEL = re.compile("[A-Za-z][A-Za-z0-9]*(?:[-_]?[A-Za-z0-9]+){0,4}")
#: 中文实词块（≥2 字）。
_CJK_RUN = re.compile("[一-鿿]{2,}")

#: 疑问句里的功能词：不参与相关性打分，否则「要写出哪几种」会污染匹配。
_QUERY_STOPWORDS = frozenset((
    "什么", "哪些", "哪个", "哪种", "哪几", "哪几种", "怎么", "如何", "怎样",
    "为何", "是什么", "多少", "几个", "需要", "应该", "可以", "能否", "是否",
    "请问", "一下", "我们", "我要", "我想", "告诉", "说说", "介绍", "解释",
    "写出", "列出", "几种", "要求", "一般", "通常", "具体", "步骤", "操作",
    "方法", "时候", "情况", "问题", "为什么",
))

#: 枚举条目的语义提示词：条目里出现这些词，才更像「答案要点」而不是噪声。
_ENUM_ITEM_HINT = re.compile(
    "(方程|电压|电流|电阻|坐标|步骤|参数|方法|指标|要求|条件|类型|种类|"
    "模式|信号|时间|器件|模块|工具|工件|基准|原点|轴|点)")


def resolve_answer_mode(value: Any = None,
                        env: Optional[Dict[str, str]] = None) -> str:
    """解析答案生成开关；未知取值 fail closed。

    优先级：显式参数 > 环境变量 V2_RAG_ANSWER_MODE > 默认 citation_only。
    与 resolve_candidate_k / resolve_evidence_select 同一口径：带空格的取值
    属于配置错误，必须暴露而非静默回落默认值。
    """
    raw = value
    if raw is None:
        environ = os.environ if env is None else env
        raw = environ.get(ENV_ANSWER_MODE)
    if raw is None:
        return DEFAULT_ANSWER_MODE
    text = str(raw)
    if text != text.strip():
        return _mode_error(raw)
    low = text.lower()
    if low in VALID_ANSWER_MODES:
        return low
    return _mode_error(raw)


def _mode_error(raw: Any):
    from src.contracts.errors import ContractError, FailCode
    raise ContractError(
        FailCode.FAIL_SCHEMA,
        "V2_RAG_ANSWER_MODE must be one of %s, got: %s"
        % (", ".join(VALID_ANSWER_MODES), str(raw)),
        detail={"answer_mode": str(raw),
                "valid": list(VALID_ANSWER_MODES),
                "note": "fail closed; default is " + DEFAULT_ANSWER_MODE})


# ---------------------------------------------------------------------------
# 文本工具（全部无正则转义）
# ---------------------------------------------------------------------------
def _norm(text: Any) -> str:
    """折叠所有空白（含全角空格/换行）为单个半角空格。"""
    return " ".join(str(text if text is not None else "").split())


def _squash(text: Any) -> str:
    """去掉全部空白，用于「原文包含」比较。"""
    return "".join(str(text if text is not None else "").split())


def split_sentences(text: Any) -> List[str]:
    """句级切分：按句末标点与换行。**不切** ①②③ 与 1、2、3 序号。"""
    raw = str(text if text is not None else "")
    if not raw.strip():
        return []
    out: List[str] = []
    buf: List[str] = []
    for ch in raw:
        if ch in _SENT_BREAKS or ch == chr(10) or ch == chr(13):
            piece = _norm("".join(buf))
            if piece:
                out.append(piece)
            buf = []
        else:
            buf.append(ch)
    tail = _norm("".join(buf))
    if tail:
        out.append(tail)

    # 超长整段再按分句符切开，避免一条结论吞掉整页。
    result: List[str] = []
    for s in out:
        if len(s) <= MAX_SENTENCE_CHARS:
            result.append(s)
            continue
        sub_buf = ""
        for cl in _split_clauses(s):
            cl = _norm(cl)
            if not cl:
                continue
            if not sub_buf:
                sub_buf = cl
            elif len(sub_buf) + len(cl) + 1 <= MAX_SENTENCE_CHARS:
                sub_buf = sub_buf + "，" + cl
            else:
                result.append(sub_buf)
                sub_buf = cl
        if sub_buf:
            result.append(sub_buf)
    return [s for s in result if s]


def _split_clauses(text: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    for ch in str(text if text is not None else ""):
        if ch in _CLAUSE_BREAKS:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


#: 疑问套语：抽取实词前先从问句里剥掉。
#: 不剥掉的话，「EtherCAT 从站数量上限是多少」会切出「是多少」这个
#: 3-gram，而「0.35A 是多少 mA」正好含它 —— 这就是 P0 缺陷的泄漏路径。
_INTERROGATIVE_PHRASES = (
    "是多少", "是什么", "是多少钱", "有多少", "有多长", "有多大",
    "哪几种", "哪几个", "哪些", "哪个", "哪种", "哪几", "什么",
    "怎么样", "怎么", "怎样", "如何", "为什么", "为何", "能否", "是否",
    "要写出", "写出", "列出", "请写出", "请列出", "请说明", "说明",
)


def strip_interrogative(query: str) -> str:
    """剥掉疑问套语，只留「问的对象 + 问的属性」。"""
    q = _norm(query)
    for p in _INTERROGATIVE_PHRASES:
        q = q.replace(p, " ")
    return _norm(q)


def _query_terms(query: str) -> List[str]:
    """从问句抽实词：中文 n-gram（n=2..4 全部）+ 型号/英文标识符。

    为什么生成所有 n-gram 而不是固定 3-gram：固定 3-gram 会把「示教器的
    作用」切成「教器的/器的作/的作用」，真正的关键词「示教器」反而不出现，
    导致相关句得分虚低（实测 2.0 < 阈值 2.5 被误判 L0）。
    全 n-gram 让「示教器」（2-gram/3-gram 都命中）按多次命中累计得分。
    """
    q = strip_interrogative(query)
    terms: List[str] = []
    for run in _CJK_RUN.findall(q):
        for n in (2, 3, 4):
            if len(run) < n:
                continue
            for i in range(0, len(run) - n + 1):
                c = run[i:i + n]
                if c in _QUERY_STOPWORDS:
                    continue
                if c not in terms:
                    terms.append(c)
    for m in _MODEL.findall(q):
        token = m.strip()
        if len(token) < 2:
            continue
        if token not in terms:
            terms.append(token)
    return terms


def _bigrams(text: str) -> List[str]:
    out: List[str] = []
    for run in _CJK_RUN.findall(text):
        for i in range(0, max(0, len(run) - 1)):
            out.append(run[i:i + 2])
    for m in _MODEL.findall(text):
        t = m.strip()
        if len(t) >= 2:
            out.append(t)
    return out


def _idf_weights(sentences: Sequence[str]) -> Dict[str, float]:
    """在候选句集合内部计算 IDF（语料只是这几句，够用且无外部依赖）。"""
    import math
    n = max(1, len(sentences))
    df: Dict[str, int] = {}
    for s in sentences:
        for g in set(_bigrams(s)):
            df[g] = df.get(g, 0) + 1
    return {k: math.log((n + 1.0) / (v + 0.5)) for k, v in df.items()}


def query_coverage(sent: str, query: str) -> float:
    """问句实义内容的「字符覆盖率」：与语料规模无关的稳定相关度。

    为什么不用 IDF 加权：IDF 需要足够大的语料才稳定。真实场景里
    citations 只有 3-5 条、切出十几句，IDF 会惩罚**所有**词
    （实测只有一句时命中关键词得分 0.58 < 任何阈值），导致正确问题
    被误判 L0。覆盖率与语料大小无关，阈值也没有量纲。

    算法：把剥掉疑问套语后的问句逐字标记，若某个字被句中出现的
    任一实义 n-gram 覆盖则计 1 分；覆盖率 = 覆盖字数 / 问句字数。
    刻意**不**给「含疑问词」「含数字」加分 —— 那正是 P0 缺陷的成因：
    「0.35A 是多少 mA」既含「是多少」又含数字，会把无关句顶到第一。
    """
    q = strip_interrogative(query)
    if not q or not sent:
        return 0.0
    chars = [ch for ch in q if ch.strip()]
    if not chars:
        return 0.0
    covered = [False] * len(chars)
    for n in (4, 3, 2):
        for i in range(0, len(chars) - n + 1):
            gram = "".join(chars[i:i + n])
            if gram in _QUERY_STOPWORDS:
                continue
            if gram in sent:
                for j in range(i, i + n):
                    covered[j] = True
    # 型号命中额外覆盖（ASCII 实体是强信号，且不参与中文 n-gram）
    for ent in _query_entities(query):
        if _entity_in_corpus(ent, sent):
            return max(sum(covered) / float(len(chars)), 1.0)
    return sum(covered) / float(len(chars))


def _score_sentence(sent: str, terms: Sequence[str],
                    idf: Dict[str, float],
                    query: str = "") -> float:
    """相关度 = 问句实义内容的字符覆盖率（0..1）。"""
    if not sent:
        return 0.0
    return query_coverage(sent, query)


#: **只认带圈/带括号的枚举序号**，不认「1、」「1.」这类普通编号。
#: 教训（真实库实测）：把「1、分析的一般步骤」「⑴．写方程式」也当枚举序号，
#: 会产出「分析的一般步骤 归纳起来」「．写方程式 仔细观察」这种伪条目，
#: 把真正的 ①②③ 挤掉。
#: 注意：交替必须用括号分组。写成 [...]|[...] 时 | 落在字符类内部，
#: 会被当成「字面竖线」，整个模式**永不匹配**（本轮实测踩过这个坑）。
_STRICT_ENUM = re.compile(
    "(?:[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]"
    "|[(（][ 　]*[一二三四五六七八九十][ 　]*[)）])")


def extract_enum_items(text: str) -> List[str]:
    """还原枚举结构：把「① 时钟方程：… ② 输出方程：… ③ 驱动方程：…」抽成条目。

    返回的是**原文片段**（截到第一个标点/括号前），不生成任何新词。

    只认带圈序号（①②③）或「（一）（二）」。普通编号「1、」「⑴．」不认，
    否则会把「1、分析的一般步骤」这类段落标题误当条目。
    """
    raw = _norm(text)
    if not raw:
        return []
    marks = list(_STRICT_ENUM.finditer(raw))
    if len(marks) < 2:
        return []
    items: List[str] = []
    for i, m in enumerate(marks):
        start = m.end()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(raw)
        body = _norm(raw[start:end])
        if not body:
            continue
        core = _norm(_split_clauses(body)[0] if body else "")
        # 去掉前导的「、．. 」等分隔符
        core = core.lstrip("、．.。;；:： 　")
        if 2 <= len(core) <= 30 and _ENUM_ITEM_HINT.search(core):
            if core not in items:
                items.append(core)
    return items


def numeric_check(sentence: str, source_text: str) -> bool:
    """句子里的每个「数值+单位」都必须在该句原文里逐字存在。

    这是 E-G10（数值与单位正确率）的机器保证：抽取式生成的数值只能来自
    原文，所以校验失败只可能来自切分时跨句拼出了原文没有的数字组合 ——
    那种情况整句丢弃。
    """
    sent_nums = _NUMERIC.findall(str(sentence if sentence is not None else ""))
    if not sent_nums:
        return True
    src_squash = _squash(source_text)
    for num, unit in sent_nums:
        if _squash(num + unit) not in src_squash:
            return False
    return True


def support_check(claim: str, chunk_ids: Sequence[str],
                  contexts: Dict[str, str]) -> bool:
    """支持性校验：结论必须能在其声明的某个 chunk 正文里定位到原片段。

    判定用「可定位片段」而非整句相等 —— 抽取时会折叠空白、截断到分句。
    要求至少 MIN_SUPPORT_CHARS 个连续字符出现在原文中。
    """
    if not claim or not chunk_ids:
        return False
    target = _norm(claim)
    if not target:
        return False
    for cid in chunk_ids:
        src = _squash(contexts.get(str(cid), ""))
        if not src:
            continue
        if _squash(target) in src:
            return True
        probes = [target[:12], target[-12:]] if len(target) > 12 else [target]
        for p in probes:
            p = p.strip("，。、；：()（） ")
            if len(p) >= MIN_SUPPORT_CHARS and _squash(p) in src:
                return True
    return False


# ---------------------------------------------------------------------------
# 缺口判定（L3）
# ---------------------------------------------------------------------------
def _query_entities(query: str) -> List[str]:
    """问句里的**硬实体**：ASCII 型号 / 英文标识符（EtherCAT、LM317、S7-1500）。

    刻意**不**把中文长串当实体。教训（本轮 P0 修复过程中实测）：
    最初把中文连续块也当实体，结果「时序电路分析要写出哪几种方程」整句
    变成一个实体，在任何证据里都不可能原样出现 -> 正确问题被误判 L3。
    中文的相关性由句级实词重叠（_score_sentence + MIN_RELEVANCE_SCORE）
    负责，这才是合适的作用域分工。

    口径与 src/rag/retrieval.py 的 extract_hard_entities 一致：
    「有辨识度的字母型号必须真的出现」，中文实词交给重叠度判据。
    """
    ents: List[str] = []
    for m in _MODEL.findall(_norm(query)):
        token = m.strip()
        if len(token) >= 2 and token not in ents:
            ents.append(token)
    return ents


def _entity_in_corpus(entity: str, corpus: str) -> bool:
    """实体是否真的出现在证据里（ASCII 不区分大小写）。"""
    if not entity:
        return False
    if entity in corpus:
        return True
    return entity.lower() in corpus.lower()


def _domain_units_for(query: str) -> Optional[frozenset]:
    """问句问的是哪个属性维度；返回该维度可接受的单位集合。"""
    for term, units in _DOMAIN_UNITS:
        if term in query:
            return units
    return None


def _has_attribute_value(sentence: str, query: str) -> bool:
    """该句是否给出了**问句所属维度**的具体数值。

    这是「问电流不能拿电流以外的值来答」的机器判据：
      * 问「从站数量上限」-> 只接受 个/条/位/种 等单位；
      * 问「LM317 最大输出电流」-> 只接受 A/mA；
      * 问句没有明确属性维度 -> 只要句中有数值即可。
    """
    want = _domain_units_for(query)
    if want is None:
        return bool(_NUMERIC.search(sentence))
    for num, unit in _NUMERIC.findall(sentence):
        if unit in want:
            return True
    return False


def _is_attribute_question(query: str) -> bool:
    """是不是「问某个具体数值/参数」的问句。"""
    q = _norm(query)
    if not _ATTRIBUTE_ASK.search(q):
        return False
    for term in _ATTRIBUTE_TERMS:
        if term in q:
            return True
    # 「从站数量上限」这类：属性词是「上限」，同时有量词/数量语义
    return bool(re.search("(几个|几条|几位|几种|多少|上限|下限|范围)", q))


def detect_gap(query: str,
               contexts: Sequence[Tuple[str, str]]) -> Optional[str]:
    """判断「问的属性在证据里是否真的存在」。返回缺口说明或 None。

    三道判据（宁可保守，宁可 L3 也不要 L4）：

      1. **实体门**：问句的核心实体（EtherCAT / LM317 / 示教器…）必须真正
         出现在证据正文里。实体完全不出现 = 主题都没命中，绝不能抽句。——
         这条堵住了「问 EtherCAT 却抽到『0.35A 是多少 mA』」的漏洞：
         那些句子与问句的实义内容零重叠。

      2. **属性数值同域**：属性问句（多少/最大/上限/数量…）要求证据里至少有
         一句同时给出「问句所属维度的数值」。问「从站数量上限」而全库只有
         电流值（A/mA）-> 维度不对 -> L3。

      3. **属性词缺失**：属性词本身在证据里根本不出现（LM317 那条）-> L3。

    第 1 条是本轮 P0 回归的直接修复；第 2 条保证不会用「别的维度的数值」
    冒充答案；第 3 条保留原有的 LM317 正确行为。
    """
    q = _norm(query)
    ctx_all = " ".join(_norm(c[1]) for c in contexts)
    if not ctx_all or not q:
        return None

    # --- 判据 1：硬实体门（对所有问句生效，不只属性问句）---
    # 只要问句点名了 ASCII 型号/标识符，证据里就必须真的出现其中之一；
    # 否则就是「检索拿到的资料根本没谈这个东西」，绝不抽句作答。
    # 这条就是 P0 缺陷（问 EtherCAT 却抽到「0.35A 是多少 mA」）的直接修复。
    ents = _query_entities(q)
    if ents and not any(_entity_in_corpus(e, ctx_all) for e in ents):
        return ("检索到的资料里没有出现「%s」，"
                "无法据此回答该问题，因此不作答以免编造。"
                % "、".join(ents[:3]))

    if not _is_attribute_question(q):
        return None

    # --- 判据 2：属性词缺失（先判，因为它的说明最具体、对学生最有用）---
    for term in _ATTRIBUTE_TERMS:
        if term in q and term not in ctx_all:
            return ("已授权资料里找不到与本问题相关的「%s」具体数值，"
                    "只检索到该主题的相邻内容，因此不作答以免编造。" % term)

    # --- 判据 3：属性数值同域 ---
    sents: List[str] = []
    for _cid, body in contexts:
        sents.extend(split_sentences(body))
    any_domain_value = any(_has_attribute_value(s, q) for s in sents)
    want = _domain_units_for(q)
    if want is not None and not any_domain_value:
        label = "、".join(sorted(want))
        return ("已授权资料里找不到与本问题相关的具体数值"
                "（该问题需要 %s 之类的量值），只检索到该主题的相邻内容，"
                "因此不作答以免编造。" % label)
    return None


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def _clean_claim(text: str) -> str:
    return _norm(text).strip("，。、；：()（） ")


def _cite_field(c: Any, key: str, default: Any = "") -> Any:
    if isinstance(c, dict):
        v = c.get(key)
    else:
        v = getattr(c, key, None)
    return default if v is None else v


def _empty(level: str = LEVEL_CITATION_ONLY) -> Dict[str, Any]:
    return {"level": level, "answer": "", "claims": [], "enum_items": [],
            "gap": None, "dropped": []}


def generate_grounded_answer(query: str,
                             citations: Sequence[Any],
                             *,
                             max_claims: int = MAX_CLAIMS) -> Dict[str, Any]:
    """从 citations 抽取式生成答案（零 LLM）。

    参数
    ----
    query     : 单个子问题（不含多问句标点）
    citations : 检索返回的 citation 字典序列，必须含 chunk_id / context_text

    返回
    ----
    dict：level / answer / claims / enum_items / gap / dropped。
    任何异常都回退 L0，绝不抛。
    """
    try:
        return _generate(query, citations, max_claims=max_claims)
    except Exception:
        return _empty()


def _generate(query: str, citations: Sequence[Any],
              *, max_claims: int) -> Dict[str, Any]:
    q = _norm(query)

    # 1) 汇集成句池：每句记住它的来源 chunk
    pairs: List[Tuple[str, Dict[str, Any]]] = []
    contexts: Dict[str, str] = {}
    meta: Dict[str, Dict[str, Any]] = {}
    for c in (citations or []):
        cid = str(_cite_field(c, "chunk_id", "") or "")
        body = _cite_field(c, "context_text", "") or _cite_field(c, "snippet", "")
        if not cid or not body:
            continue
        contexts[cid] = str(body)
        meta[cid] = {"heading": str(_cite_field(c, "heading", "") or ""),
                     "title": str(_cite_field(c, "title", "") or ""),
                     "locator": str(_cite_field(c, "locator", "") or "")}
        for s in split_sentences(body):
            pairs.append((s, {"chunk_id": cid}))

    if not pairs:
        return _empty()

    # 2) 缺口判定优先于抽取：属性缺失时**不抽取**，直接 L3
    gap = detect_gap(q, [(cid, contexts[cid]) for cid in contexts])
    if gap:
        res = _empty(LEVEL_GAP_ABSTAIN)
        res["gap"] = gap
        return res

    # 3) IDF 加权相关句筛选
    terms = _query_terms(q)
    idf = _idf_weights([s for s, _ in pairs])
    scored: List[Tuple[float, str, Dict[str, Any]]] = []
    for s, origin in pairs:
        sc = _score_sentence(s, terms, idf, q)
        if sc >= MIN_RELEVANCE_SCORE:
            scored.append((sc, s, origin))
    if not scored:
        return _empty()
    scored.sort(key=lambda x: -x[0])

    # 4) 枚举结构还原：**在整块正文上**做，而不是逐句。
    #    真实课件里 ①②③ 常常跨句（① 在上句末尾、②③ 各自成句），
    #    逐句扫描只得到 0-1 个条目，结构就还原不出来（实测 Q1 丢答案）。
    #    条目还必须与问句有实义重叠，防止把无关列表当答案要点。
    enum_items: List[str] = []
    enum_owner: Optional[str] = None
    for cid in contexts:
        items = extract_enum_items(contexts[cid])
        keep = [it for it in items
                if any(t in it for t in terms if t not in _QUERY_STOPWORDS)]
        if len(keep) >= 2 and len(keep) > len(enum_items):
            enum_items = keep
            enum_owner = cid

    # 5) 支持性 + 数值校验，逐条生成 claims
    claims: List[Dict[str, Any]] = []
    dropped: List[Dict[str, str]] = []
    seen = set()
    for sc, s, origin in scored:
        claim = _clean_claim(s)
        if not claim or claim in seen:
            continue
        cid = origin["chunk_id"]
        if not numeric_check(claim, contexts.get(cid, "")):
            dropped.append({"text": claim, "reason": "NUMERIC_MISMATCH"})
            continue
        # 数值**同域**校验（E-G4/E-G10）：问「从站数量上限」不能拿「0.35A」
        # 这种电流值当答案。只要该句含数值且都不属于问句维度，就丢弃。
        if (_NUMERIC.search(claim) and not _has_attribute_value(claim, q)
                and _domain_units_for(q) is not None):
            dropped.append({"text": claim, "reason": "NUMERIC_DOMAIN_MISMATCH"})
            continue
        if not support_check(claim, [cid], contexts):
            dropped.append({"text": claim, "reason": "UNSUPPORTED"})
            continue
        seen.add(claim)
        claims.append({"text": claim, "chunk_id": cid,
                       "heading": meta.get(cid, {}).get("heading", ""),
                       "title": meta.get(cid, {}).get("title", ""),
                       "locator": meta.get(cid, {}).get("locator", ""),
                       "numeric_ok": True,
                       "score": round(float(sc), 3)})
        if len(claims) >= max_claims:
            break

    if not claims and not enum_items:
        res = _empty()
        res["dropped"] = dropped
        return res

    # 6) 组装答案正文
    body = _compose(claims, enum_items, enum_owner, meta)
    if not body:
        res = _empty()
        res["dropped"] = dropped
        return res
    return {"level": LEVEL_GROUNDED, "answer": body, "claims": claims,
            "enum_items": enum_items, "gap": None, "dropped": dropped}


def _compose(claims: Sequence[Dict[str, Any]], enum_items: Sequence[str],
             enum_owner: Optional[str],
             meta: Dict[str, Dict[str, Any]]) -> str:
    """把结论拼成人读的答案：枚举优先成句，其余按相关度补证。"""
    parts: List[str] = []
    if enum_items:
        parts.append("根据已授权资料，需要写出：" + "、".join(enum_items) + "。")
    for cl in claims:
        t = cl["text"]
        if enum_items and any(it in t for it in enum_items):
            continue          # 已由枚举句覆盖，不重复展开
        parts.append(t.rstrip("。；;") + "。")
    if not parts:
        return ""
    srcs: List[str] = []
    if enum_owner:
        s = _fmt_src(meta.get(enum_owner) or {})
        if s:
            srcs.append(s)
    for cl in claims:
        s = _fmt_src(cl)
        if s and s not in srcs:
            srcs.append(s)
    out = "".join(parts)
    if srcs:
        out += chr(10) + "（依据：" + "；".join(srcs[:3]) + "）"
    return out


def _fmt_src(meta: Dict[str, Any]) -> str:
    title = str(meta.get("title") or meta.get("heading") or "").strip()
    locator = str(meta.get("locator") or "").strip()
    if title and locator:
        return title + "（" + locator + "）"
    return title or locator


# ---------------------------------------------------------------------------
# 与 Agent 层对接的便捷函数
# ---------------------------------------------------------------------------
CITATION_ONLY_PREFIX = "依据当前课次已授权资料："


def format_citation_only(evidences: Sequence[Dict[str, Any]]) -> str:
    """改造前的原样格式（逐字节保持）：文件名+标题+页码清单。"""
    return CITATION_ONLY_PREFIX + "；".join(
        str(e.get("summary", "")) for e in evidences)


def format_grounded(query: str,
                    citations: Sequence[Any],
                    evidences: Sequence[Dict[str, Any]],
                    *,
                    max_claims: int = MAX_CLAIMS) -> Dict[str, Any]:
    """生成答案，失败/缺口时给出与 citation_only 兼容的降级文本。

    返回 answer / level / claims / enum_items / gap / fallback；
    fallback=True 表示调用方应改用 format_citation_only 的结果。
    这样 nodes.py 只需一处分派，不必在节点里写分支逻辑。
    """
    try:
        res = generate_grounded_answer(query, citations, max_claims=max_claims)
    except Exception:
        res = _empty()
    lvl = res.get("level")
    if lvl == LEVEL_GROUNDED and res.get("answer"):
        res["fallback"] = False
        return res
    if lvl == LEVEL_GAP_ABSTAIN and res.get("gap"):
        res["answer"] = "资料缺口：" + str(res["gap"])
        res["fallback"] = False
        return res
    res["answer"] = format_citation_only(evidences)
    res["fallback"] = True
    return res
