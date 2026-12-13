# -*- coding: utf-8 -*-
"""独立证据精选阶段（RAG-EVIDENCE-SELECTION-04 / Round 21-D）。

问题（为什么需要这一层）
------------------------
Round 21-C 已经证明：把候选数从 3 扩到 10，post_abstention_evidence_recall 从
0.5362(37/69) 涨到 0.8116(56/69)。但**多召回不等于多支持**——10 条候选里真正
回答该子问题的往往只有 1-2 条：

  * 同一页课件有多个「转换副本」，正文几乎相同，把 top-3 全占满；
  * 教学元话语页（【教师怎么说】【建议时间】）因为复述了课件主题词而排在前排；
  * 页码/幻灯片号被当成关键词命中（「33」「15」）。

于是「按 BM25 排名截断前 3 条」把真正支持答案的那一条挤在外面。
本模块做的是**独立的选择阶段**：不是重新排序召回，而是在已经进 top-k 的候选里，
按「问句实际要求的实体 / 属性 / 限定条件 / 参数数值与单位」挑出真正支撑答案的
少数几条。

判据（纯规则，默认无需模型）
----------------------------
1. **需求抽取**（extract_requirements）
   - 实体：问句里的 ASCII 专名（MoveL / LM317 / RobotStudio）、硬实体
   - 数值：问句里出现的具体数值（220V / 0.3V / 9V）
   - 属性维度：复用 src.rag.dimensions 的维度词表（电流/电压/扭矩/数量上限…）
   - 限定条件：问值型 / 概念型 / 计算型，决定要不要套属性门控

2. **需求覆盖打分**（score_candidate）
   - 问句实义 bigram 的 IDF 加权覆盖率（候选集内统计，不查外部语料）
   - 减去「教学套话密度」：我们/你们/学生/教师/课堂… 这类元话语越浓，
     越说明这一页是在**讲怎么教**，而不是在**答这个问题**

3. **需求硬闸门**（requirement_gate）——本模块的核心契约
   - 问句要求的 ASCII 实体在候选里一个都没有 -> 不通过
   - 问句给出了具体数值，候选一个都没提 -> 不通过
   - 问值型 + 属性维度：候选完全没有覆盖该维度 -> 不通过
   **单纯含相关概念 != 支持具体答案**：说到 EtherCAT 不等于回答了「从站数量
   上限」；说到 LM317 不等于给出了「最大输出电流」。闸门失败的理由码可审计。

4. **选择性输出**（select_evidence）
   - 通过闸门的候选才可能入选；最多输出 k 条（k = answer_citation_k）
   - 若通过的不足 k 条，**就只输出这几条**，不拿闸门失败的候选凑数
   - 输出保持原引用 id 与相对顺序，确保现有引用核验器（verify_citations）
     能原样解析；不新造 chunk 格式

安全与边界
----------
* 纯函数：不读文件、不连库、不发网络请求、不 import 业务写路径。
* 不接收课程 / 班级 / scope 参数——授权过滤在检索 SQL 里已经完成（FILTER
  BEFORE RANK），本模块只在**已授权候选**内部做选择，不可能放宽授权。
* 不硬编码评测题面 / 答案 / doc_id / 样本 ID：只有通用词表与通用规则。
* 开关关闭时整个模块不被调用（由 library_service 的开关分支保证）。
"""
from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 开关（默认关，未知值 fail closed）
# ---------------------------------------------------------------------------
#: 环境变量：启用独立证据精选阶段。默认关闭 = 与 Round 21-C 逐字节一致。
ENV_EVIDENCE_SELECT = "V2_RAG_EVIDENCE_SELECT"

DEFAULT_EVIDENCE_SELECT = False

#: 明确真值 / 假值。**其余任何取值都算配置错误**（fail closed），
#: 不允许「写成 2 被静默当成关闭」——那会让运维以为开了精选实际没开。
_TRUE_VALUES = ("1", "true", "yes", "on")
_FALSE_VALUES = ("0", "false", "no", "off")


def resolve_evidence_select(value: Any = None,
                            env: Optional[Dict[str, str]] = None) -> bool:
    """解析精选开关；未知取值 ContractError(FAIL_SCHEMA) 失败关闭。

    优先级：显式构造参数 > 环境变量 V2_RAG_EVIDENCE_SELECT > 默认关闭。
    不做 strip/lower 容错之外的处理：带空格属于配置错误，必须暴露。
    """
    raw = value
    if raw is None:
        environ = os.environ if env is None else env
        raw = environ.get(ENV_EVIDENCE_SELECT)
    if raw is None:
        return DEFAULT_EVIDENCE_SELECT
    text = str(raw)
    if text != text.strip():
        raise _config_error(raw)
    low = text.lower()
    if low in _TRUE_VALUES:
        return True
    if low in _FALSE_VALUES:
        return False
    raise _config_error(raw)


def _config_error(raw: Any):
    """构造与 library_service 同款契约错误（惰性 import，避免模块导入依赖）。"""
    from src.contracts.enums import FailCode
    from src.contracts.errors import ContractError
    return ContractError(
        FailCode.FAIL_SCHEMA,
        "V2_RAG_EVIDENCE_SELECT / evidence_select must be one of %s, got: %s"
        % (", ".join(_TRUE_VALUES + _FALSE_VALUES), str(raw)),
        detail={"evidence_select": str(raw),
                "valid": list(_TRUE_VALUES + _FALSE_VALUES),
                "note": "fail closed; default is off"},
    )


def is_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """供调用方判断开关；未知取值抛 ContractError（fail closed，不静默）。"""
    return resolve_evidence_select(None, env)


# ---------------------------------------------------------------------------
# 文本工具（纯字符串，无外部依赖）
# ---------------------------------------------------------------------------
_CJK = re.compile(r"[\u4e00-\u9fff]")
_ASCII_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{1,}")
_NUM_UNIT = re.compile(
    r"\d+(?:\.\d+)?\s*(?:[a-zA-Z%°℃]{1,6}|个|条|根|点|次|米|秒|分钟|小时|天|年"
    r"|欧|伏|安|瓦|牛|转|课时|人)?")
_WS = re.compile(r"\s+")

#: 高频虚词组合：不构成「这个问题在问什么」的实义信息。
_STOP_BIGRAMS = frozenset({
    "的了", "了和", "和与", "与及", "及是", "是在", "在有", "有对", "对为", "为把",
    "把被", "被从", "从到", "到对", "对于", "于是", "是把", "是将", "是将",
    "如何", "什么", "怎么", "哪些", "哪个", "一般", "可以", "需要", "应该",
    "这个", "那个", "它", "他们", "我们", "你们",
})

#: 教学元话语词：出现越密集，越说明这一页在「讲怎么教」而不是「答这个问题」。
#: 这不是领域同义词表，而是通用文体信号，任何学段/学科的教案都适用。
_TEACHER_TALK = ("我们", "你们", "大家", "课堂", "学生", "教师", "同学",
                 "教学", "建议", "提问", "环节", "课时", "教案")

#: 候选 dict 里可能承载正文的字段（顺序即优先级）。
_TEXT_KEYS = ("context_text", "snippet")
_BODY_KEYS = ("body_text", "body")
_NOTES_KEYS = ("notes_text", "notes")


def _field(c: Any, name: str) -> Any:
    """兼容 dict / sqlite3.Row / 对象三种载体取字段。"""
    if c is None:
        return None
    if isinstance(c, dict):
        return c.get(name)
    try:
        return c[name]
    except (KeyError, IndexError, TypeError):
        pass
    return getattr(c, name, None)


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def normalize(text: Any) -> str:
    """归一化：小写、去空白、数字折叠为 #。

    为什么折叠数字：候选常带页码/幻灯片编号（「33」「15」「022 / 107」），
    这些数字与问题无关，却是 BM25 的高频命中来源；归一化后避免它们干扰
    覆盖率的形态学比较。
    """
    s = _WS.sub("", _s(text).lower())
    return re.sub(r"\d+", "#", s)


def bigrams(text: Any) -> List[str]:
    """中文 bigram（与检索层同源的切分粒度），丢弃含非中日韩字符的组合。"""
    s = _s(text)
    return [s[i:i + 2] for i in range(len(s) - 1)
            if _CJK.fullmatch(s[i]) and _CJK.fullmatch(s[i + 1])]


def _clean_query(query: Any) -> str:
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", _s(query))


def body_text(candidate: Any) -> str:
    """候选的「本页正文」：优先 context_text，否则 body_text + notes_text。

    context_text 是 provenance 里已拼好的正文（body + notes）。
    走 SQL 行直传时没有该字段，则用 body_text/notes_text 现场拼。
    """
    for key in _TEXT_KEYS:
        v = _field(candidate, key)
        if v and str(v).strip():
            return str(v)
    parts = [_s(_field(candidate, k)) for k in _BODY_KEYS]
    parts += [_s(_field(candidate, k)) for k in _NOTES_KEYS]
    return " ".join(p for p in parts if p)


def full_text(candidate: Any) -> str:
    """候选全文（标题 + 正文 + 备注），用于文体统计。"""
    return " ".join([_s(_field(candidate, "heading")),
                     body_text(candidate),
                     _s(_field(candidate, "notes_text")),
                     _s(_field(candidate, "title"))])


# ---------------------------------------------------------------------------
# 1) 需求抽取
# ---------------------------------------------------------------------------
#: 计算/选型类问法：问「怎么算出来」，不要求候选给出某个具体取值。
_CALC_CUES = ("怎么算", "如何算", "怎么计算", "如何计算", "按多少算", "怎么求",
              "如何求", "怎么推导", "如何推导", "怎么选", "如何选", "怎么配",
              "怎么接", "如何接", "怎么用", "如何用")

#: 步骤/顺序类问法：答案形态是流程。
_STEP_CUES = ("步骤", "顺序", "先后", "流程", "怎么排查", "如何排查")


def extract_requirements(query: str) -> Dict[str, Any]:
    """抽取「这个子问题到底在要什么」。纯规则，不查表、不查库。

    返回：
      terms        —— 实义 bigram（去掉高频虚词）
      ascii_names  —— 问句里的英文专名（MoveL / LM317 / ABB / RobotStudio）
      numbers      —— 问句里的具体数值（220V / 0.3V / 9V / 4课时）
      dimensions   —— 属性维度（复用 dimensions 的词表与分类）
      core_dims    —— 属性本体维度（真正需要被覆盖的那些）
      is_value     —— 是否问具体取值（决定属性门控是否适用）
      is_step      —— 是否问步骤/顺序
    """
    q = _s(query)
    clean = _clean_query(q)
    terms = [b for b in bigrams(clean) if b not in _STOP_BIGRAMS]
    ascii_names: List[str] = []
    for m in _ASCII_NAME.findall(q):
        # 纯数字/单位后缀不算专名；全大写的常见单位（V/A/W）也排除
        if m.lower() in ("v", "a", "w", "mm", "cm", "kg", "hz", "dc", "ac"):
            continue
        if m not in ascii_names:
            ascii_names.append(m)
    numbers: List[str] = []
    for m in _NUM_UNIT.findall(q):
        if not re.search(r"\d", m):
            continue
        tok = _WS.sub("", m).lower()
        # 单个 1-2 位整数（如「三块」里的数字不存在；「2 组」）过于泛化，不作为硬要求
        if re.fullmatch(r"#", normalize(tok)):
            continue
        if len(tok) <= 2 and tok.isdigit():
            continue
        numbers.append(tok)
    dims: List[str] = []
    core_dims: List[str] = []
    is_value = False
    try:
        from src.rag import dimensions as _dims
        dims = list(_dims.extract_dimensions(q))
        value_q = _dims.is_value_question(q)
        concept_q = _dims.is_concept_question(q)
        calc_q = _dims.is_calculation_question(q)
        core, mod = _dims.split_dimensions(dims)
        core_dims = list(core if core else mod)
        is_value = bool(dims) and value_q and not concept_q and not calc_q
    except Exception:  # noqa: BLE001 - 维度模块异常不得让精选整体失效
        dims, core_dims, is_value = [], [], False
    is_calc = any(c in q for c in _CALC_CUES)
    is_step = any(c in q for c in _STEP_CUES)
    return {
        "query": q,
        "terms": terms,
        "ascii_names": ascii_names,
        "numbers": numbers,
        "dimensions": dims,
        "core_dims": core_dims,
        "is_value": is_value,
        "is_concept": bool(dims) and not is_value and not is_calc,
        "is_calc": is_calc,
        "is_step": is_step,
    }


# ---------------------------------------------------------------------------
# 2) 需求硬闸门
# ---------------------------------------------------------------------------
GATE_OK = "OK"
GATE_ENTITY_MISSING = "ENTITY_NOT_IN_CANDIDATE"
GATE_NUMBER_MISSING = "NUMBER_NOT_IN_CANDIDATE"
GATE_DIM_MISSING = "DIMENSION_NOT_COVERED"


def requirement_gate(query: str, candidate: Any,
                     requirements: Optional[Dict[str, Any]] = None
                     ) -> Tuple[bool, str]:
    """候选是否真的满足问句的具体要求（而不是「主题相关」）。

    这是本模块的核心契约：**单纯含相关概念 != 支持具体答案**。
    返回 (passed, reason)；reason 可审计，供观测面与人工复核。

    三条判定，全部是「问句明确要求了，候选却拿不出来」：
      1) 问句有 ASCII 专名（型号/指令/软件名），候选一个都没提 -> 拒绝
      2) 问句给出了具体数值，候选一个都没提 -> 拒绝
      3) 问值型 + 属性维度，候选完全没有覆盖该维度 -> 拒绝
    """
    req = requirements if requirements is not None else extract_requirements(query)
    # 两个文本视图，用途严格分开：
    #   raw_*  —— **不折叠数字**，用于实体/数值的精确匹配。
    #   为什么不能用 normalize：normalize 会把 "LM317" 变成 "lm##"、
    #   把 "9V" 变成 "#v"，那样实体与数值永远匹配不上，闸门会毫无理由地
    #   把每一条候选都拒掉（这是一个真实的正确性 bug，已用单测锁死）。
    #   norm_* —— 折叠数字，仅用于 bigram 形态学比较（覆盖率）。
    raw_body = body_text(candidate) + " " + _s(_field(candidate, "notes_text"))
    raw_full = (raw_body.lower() + " "
                + _s(_field(candidate, "heading")).lower())

    names = req.get("ascii_names") or []
    if names:
        if not any(n.lower() in raw_full for n in names):
            return False, GATE_ENTITY_MISSING

    numbers = req.get("numbers") or []
    if numbers:
        # 数值匹配同样用原文；大小写与空白归一化后比较。
        compact = re.sub(r"\s+", "", raw_body)
        if not any(re.sub(r"\s+", "", n) in compact for n in numbers):
            return False, GATE_NUMBER_MISSING

    if req.get("is_value"):
        core = req.get("core_dims") or []
        if core:
            try:
                from src.rag import dimensions as _dims
                raw_text = (body_text(candidate) + " "
                            + _s(_field(candidate, "notes_text")))
                covered = [d for d in core if _dims.dimension_covered(d, raw_text)]
            except Exception:  # noqa: BLE001
                covered = []
            if not covered:
                return False, GATE_DIM_MISSING
    return True, GATE_OK


# ---------------------------------------------------------------------------
# 3) 需求覆盖打分
# ---------------------------------------------------------------------------
def build_idf(candidates: Sequence[Any]) -> Dict[str, float]:
    """候选集内 IDF（不查外部语料，避免引入新的依赖与口径）。

    用候选集内统计而不是全库统计：精选的职责是「在这 10 条里挑」，
    用集合内区分度恰好合适；也避免每次检索多打一趟库。
    """
    n = len(candidates)
    if n <= 0:
        return {}
    df: Dict[str, int] = {}
    for c in candidates:
        for b in set(bigrams(normalize(body_text(c)))):
            df[b] = df.get(b, 0) + 1
    return {b: math.log((n + 1.0) / (v + 1.0)) + 1.0 for b, v in df.items()}


def teacher_talk_density(candidate: Any) -> float:
    """教学元话语密度（0-1）。越高越像「教师讲稿页」而不是「知识答案页」。"""
    t = normalize(full_text(candidate))
    n = len(t)
    if n <= 0:
        return 0.0
    hits = sum(t.count(w) for w in _TEACHER_TALK)
    return hits / float(n)


def term_coverage(query: str, candidate: Any, idf: Optional[Dict[str, float]] = None,
                  requirements: Optional[Dict[str, Any]] = None) -> float:
    """问句实义 bigram 的加权覆盖率（0-1）。

    idf 提供时按区分度加权：命中「从站」比命中「的」有意义得多。
    """
    req = requirements if requirements is not None else extract_requirements(query)
    terms = req.get("terms") or []
    if not terms:
        return 0.0
    text = normalize(body_text(candidate))
    total = 0.0
    got = 0.0
    for b in terms:
        w = 1.0 if not idf else float(idf.get(b, 1.0))
        total += w
        if b in text:
            got += w
    return got / total if total > 0 else 0.0


#: 教学套话惩罚系数（离线在开发集上比较 0/1/1.5/2/2.5 后取 2.0：
#: 1.0-2.5 区间结果稳定，2.0 位于平台中部，不是尖峰拟合值）。
DEFAULT_TALK_PENALTY = 2.0


def score_candidate(query: str, candidate: Any,
                    idf: Optional[Dict[str, float]] = None,
                    requirements: Optional[Dict[str, Any]] = None,
                    talk_penalty: float = DEFAULT_TALK_PENALTY) -> Dict[str, Any]:
    """单候选的「支持该问题」得分（越大越支持）。返回可审计分项。"""
    req = requirements if requirements is not None else extract_requirements(query)
    coverage = term_coverage(query, candidate, idf=idf, requirements=req)
    talk = teacher_talk_density(candidate)
    passed, reason = requirement_gate(query, candidate, requirements=req)
    score = coverage - talk_penalty * talk
    return {
        "coverage": round(coverage, 6),
        "talk_density": round(talk, 6),
        "score": round(score, 6),
        "gate_pass": bool(passed),
        "gate_reason": reason,
    }


# ---------------------------------------------------------------------------
# 4) 选择性输出
# ---------------------------------------------------------------------------
#: 精选失败时的兜底：不改变任何行为，直接把候选按原顺序交回调用方。
FALLBACK_NO_QUERY_TERMS = "NO_QUERY_TERMS"
FALLBACK_NO_CANDIDATES = "NO_CANDIDATES"
FALLBACK_ALL_GATED = "ALL_GATED_OUT"
FALLBACK_ERROR = "SELECTOR_ERROR"


def select_evidence(query: str, candidates: Sequence[Any],
                    k: int = 3) -> Dict[str, Any]:
    """在已授权候选内部选出真正支持问题的最多 k 条。

    返回：
      selected  —— 选中的候选（**原对象、原相对顺序**，引用 id 不变）
      n_in / n_out / k
      applied   —— 是否真的做了选择（False 表示走了兜底，行为等同截断）
      fallback  —— 兜底原因（applied=False 时）
      gated_out —— 被需求闸门排除的候选数
      per       —— 逐候选审计记录（分数分项 + 闸门结论 + 是否入选）

    兜底原则（安全优先）：
      * 问句没有实义 bigram -> 无法判断，按原顺序截断（不改行为）
      * 候选为空 -> 空结果
      * 全部候选都被闸门排除 -> **不静默返回空**，而是退回原顺序截断，
        并在 fallback 里记 ALL_GATED_OUT。理由：闸门是「择优」不是「拒答」，
        拒答由 assess_evidence 负责，两件事不能混淆（否则会改变误拒率）。
      * 任何异常 -> 退回原顺序截断（fail safe，不放大也不缩小召回）
    """
    items = list(candidates or [])
    kk = max(1, int(k))
    if not items:
        return {"selected": [], "n_in": 0, "n_out": 0, "k": kk,
                "applied": False, "fallback": FALLBACK_NO_CANDIDATES,
                "gated_out": 0, "per": [], "requirements": {}}
    try:
        req = extract_requirements(query)
        if not req.get("terms"):
            return {"selected": items[:kk], "n_in": len(items),
                    "n_out": min(len(items), kk), "k": kk, "applied": False,
                    "fallback": FALLBACK_NO_QUERY_TERMS, "gated_out": 0,
                    "per": [], "requirements": req}
        idf = build_idf(items)
        per: List[Dict[str, Any]] = []
        scored: List[Tuple[float, int]] = []
        gated_out = 0
        for i, c in enumerate(items):
            info = score_candidate(query, c, idf=idf, requirements=req)
            rec = dict(info)
            rec["position"] = i
            rec["chunk_id"] = _field(c, "chunk_id")
            per.append(rec)
            if info["gate_pass"]:
                scored.append((info["score"], i))
            else:
                gated_out += 1
        if not scored:
            # 全部被闸门排除：退回原顺序截断，交回调用方与拒答判据处理
            for rec in per:
                rec["selected"] = False
            return {"selected": items[:kk], "n_in": len(items),
                    "n_out": min(len(items), kk), "k": kk, "applied": False,
                    "fallback": FALLBACK_ALL_GATED, "gated_out": gated_out,
                    "per": per, "requirements": req}
        # 通过闸门的按得分降序取前 k；分数相同时保持原排名（稳定、可复现）。
        #
        # 关于「同内容副本」的实测结论（务必保留，别再重复踩）：
        # 真实库同一页常被切成多份「转换副本」，正文归一化后完全相同，
        # 它们之间的分数差只来自排版噪声。试过「同指纹组只保留排名最靠前
        # 的代表」，在开发集上净效果为 -1（救回 1 条、丢失 2 条），因此**不做**
        # 副本折叠。原因：GT 的 chunk_id 与哪个副本排第一没有稳定对应关系
        # （同一页内容可能被两个不同文档各引一次，GT 落在后一份上）。
        # 折叠副本是「不可逆」的取舍，在没有独立验证集之前不引入。
        scored.sort(key=lambda x: (-x[0], x[1]))
        chosen = sorted(i for _s, i in scored[:kk])
        chosen_set = set(chosen)
        for rec in per:
            rec["selected"] = rec["position"] in chosen_set
        return {"selected": [items[i] for i in chosen],
                "n_in": len(items), "n_out": len(chosen), "k": kk,
                "applied": True, "fallback": "", "gated_out": gated_out,
                "per": per, "requirements": req}
    except Exception as exc:  # noqa: BLE001 - 精选失败绝不影响既有召回与拒答
        return {"selected": items[:kk], "n_in": len(items),
                "n_out": min(len(items), kk), "k": kk, "applied": False,
                "fallback": "%s:%s" % (FALLBACK_ERROR, type(exc).__name__),
                "gated_out": 0, "per": [], "requirements": {}}


def summarize(selection: Dict[str, Any]) -> Dict[str, Any]:
    """把选择结果压成可放进检索观测面的小 dict（不含正文，避免日志膨胀）。"""
    req = selection.get("requirements") or {}
    return {
        "applied": bool(selection.get("applied")),
        "fallback": selection.get("fallback") or "",
        "k": selection.get("k"),
        "n_in": selection.get("n_in"),
        "n_out": selection.get("n_out"),
        "gated_out": selection.get("gated_out"),
        "requirements": {
            "n_terms": len(req.get("terms") or []),
            "ascii_names": list(req.get("ascii_names") or []),
            "numbers": list(req.get("numbers") or []),
            "dimensions": list(req.get("dimensions") or []),
            "core_dims": list(req.get("core_dims") or []),
            "is_value": bool(req.get("is_value")),
        },
        "chosen": [{"chunk_id": r.get("chunk_id"),
                    "score": r.get("score"),
                    "coverage": r.get("coverage"),
                    "gate_reason": r.get("gate_reason")}
                   for r in (selection.get("per") or []) if r.get("selected")],
    }


__all__ = [
    "ENV_EVIDENCE_SELECT", "DEFAULT_EVIDENCE_SELECT", "resolve_evidence_select",
    "is_enabled", "DEFAULT_TALK_PENALTY",
    "GATE_OK", "GATE_ENTITY_MISSING", "GATE_NUMBER_MISSING", "GATE_DIM_MISSING",
    "FALLBACK_NO_QUERY_TERMS", "FALLBACK_NO_CANDIDATES", "FALLBACK_ALL_GATED",
    "FALLBACK_ERROR",
    "normalize", "bigrams", "body_text", "full_text",
    "extract_requirements", "requirement_gate", "build_idf",
    "teacher_talk_density", "term_coverage", "score_candidate",
    "select_evidence", "summarize",
]
