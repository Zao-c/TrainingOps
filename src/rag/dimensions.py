# -*- coding: utf-8 -*-
"""参数级证据充分性判据（RAG-ROUND21C / 显式开关灰度，默认关闭）。

问题（为什么需要这一层）
------------------------
检索命中实体 != 能回答该实体的**具体参数**。真实库里有大量这种情形：

  * 文档提到 EtherCAT，但没有回答「从站数量上限是多少」
  * 文档提到 LM317，但没有明确「最大输出电流是多少」
  * 文档提到 KUKA，但没有 KR HX 系列的「手腕最大扭矩」

旧判据只检查「查询里的实体/术语在语料中存在吗」，实体存在就放行，
于是这类问句会被当成「有依据」而给出不支撑的引用。本模块补的是**第二层**：
在实体已存在的前提下，再检查候选正文是否覆盖了查询所问的**属性维度**。

设计原则（与任务书 8 条逐条对应）
--------------------------------
1. 检索命中实体 != 能回答具体参数  -> 本模块只做「维度覆盖」这一层检查。
2. 对明确的数值/单位/范围问题必须检查属性 -> 仅当问句是「问值型」且含维度词时启用。
3. 不得只根据专业名词重合就放行 -> 覆盖检查看的是维度词本身，不是主题词。
4. 不硬编码评测题/答案/doc_id/样本 ID -> 本模块只有通用词表与通用规则。
5. 不编造缺失参数 -> 判据只做「拒答」决策，从不生成数值。
6. 保留两种语义 -> 只返回 INSUFFICIENT_EVIDENCE，不引入第三种。
7. 开关关闭逐字节一致 -> 由 retrieval.assess_evidence 内的开关分支保证，
   本模块在关闭时根本不会被调用。
8. 建立误拒对照 -> 由 tests/unit/test_round21c_dim_*.py 覆盖。

边界
----
纯函数，不读文件、不连库、不发网络请求、不 import 业务写路径。
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Sequence, Tuple

#: 环境变量开关（默认关闭）。只有显式置为 1/true/yes/on 才启用。
DIM_CHECK_ENV = "V2_EVIDENCE_DIM_CHECK"

#: 判据不适用时的返回值，调用方据此完全跳过本层（保持旧行为）。
NOT_APPLICABLE = "NOT_APPLICABLE"

#: 维度覆盖不足时给出的证据码（语义归入 INSUFFICIENT_EVIDENCE）。
DIM_NOT_IN_CANDIDATES = "DIMENSION_NOT_IN_CANDIDATES"


def is_enabled(env: "os._Environ[str] | Dict[str, str] | None" = None) -> bool:
    """开关是否开启。默认关闭；只认明确的真值，避免误开。"""
    src = os.environ if env is None else env
    raw = str(src.get(DIM_CHECK_ENV, "") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# 1) 属性维度词表
# ---------------------------------------------------------------------------
#: 维度 = (规范名, 该维度在中文问句里的常见说法)。
#: 只收**属性名词**，不收任何具体问句、评测 ID、doc_id、数值答案。
#: 覆盖任务书要求的九类：最大/最小值、数量上限、电流/电压/功率、扭矩、
#: 设备型号、报警代码、带宽与采样率、时间/次数/单位。
DIMENSION_SPECS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("max_value", ("最大值", "最大", "最高", "峰值", "上限")),
    ("min_value", ("最小值", "最小", "最低", "下限")),
    ("count_limit", ("数量上限", "数量", "个数", "条数", "根数", "点数",
                     "通道数", "接口数", "从站数量", "站数")),
    ("current", ("电流", "安培", "毫安", "额定电流")),
    ("voltage", ("电压", "伏特", "压降", "额定电压")),
    ("power", ("功率", "瓦特", "耗散功率")),
    ("torque", ("扭矩", "力矩", "转矩", "牛米", "Nm")),
    ("model", ("型号", "型号是", "什么型号", "哪款", "什么规格")),
    ("alarm_code", ("报警码", "报警号", "故障码", "错误码", "报警代码")),
    ("bandwidth", ("带宽", "采样率", "采样频率", "采样速度")),
    ("time_span", ("寿命", "时长", "周期", "时间", "耗时", "间隔")),
    ("count_times", ("次数", "几次", "多少次", "频次")),
    ("unit_measure", ("单位", "量纲")),
    ("precision", ("精度", "准确度", "误差", "分辨率")),
    ("speed", ("转速", "速度", "节拍")),
    ("temperature", ("温度", "温升")),
    ("dimension_size", ("线宽", "尺寸", "直径", "半径", "厚度", "长度", "距离")),
)

#: 修饰性维度：只表达「程度/界限」，本身不是被问的属性本体。
#: 它们不能独立证明「证据回答了问题」——「最大负载 6kg」不能回答「最大扭矩」。
MODIFIER_DIMENSIONS = frozenset({'max_value', 'min_value'})

#: 核心维度：属性本体。查询问到哪个，就要求候选真的覆盖哪个。
CORE_DIMENSIONS = frozenset({
    'count_limit', 'current', 'voltage', 'power', 'torque', 'model',
    'alarm_code', 'bandwidth', 'time_span', 'count_times', 'unit_measure',
    'precision', 'speed', 'temperature', 'dimension_size',
})


def split_dimensions(dims):
    # 把抽到的维度分成（核心维度, 修饰维度）。
    core = [d for d in dims if d in CORE_DIMENSIONS]
    mod = [d for d in dims if d in MODIFIER_DIMENSIONS]
    return core, mod


#: 预编译：把每个维度的所有说法按长度降序（长词优先，避免「最大」抢先命中「最大值」）。
_DIM_PATTERNS: Tuple[Tuple[str, Tuple[str, ...]], ...] = tuple(
    (name, tuple(sorted(terms, key=len, reverse=True)))
    for name, terms in DIMENSION_SPECS
)

#: 「问值型」疑问线索：问句在问一个具体取值/范围，而不是在问概念。
_VALUE_CUES: Tuple[str, ...] = (
    "多少", "多大", "多高", "多长", "多重", "多远", "多快",
    "几兆", "几欧", "几安", "几伏", "几瓦", "几个", "几条", "几根", "几次",
    "是多少", "是什么值", "什么值", "等于多少", "取值范围", "范围是",
    "上限是", "下限是", "阈值", "不能超过", "最多", "最少", "至少要",
)

#: 「概念问型」线索：问「是什么 / 为什么 / 怎么用」，此时**不应**套用参数判据。
#: 这些问法即便含维度词（如「电压是什么」），答案也是概念而非具体数值。
_CONCEPT_CUES: Tuple[str, ...] = (
    "是什么", "什么叫", "什么是", "啥是", "为什么", "为啥", "怎么回事",
    "有什么用", "的作用", "作用是", "如何理解", "怎么理解", "原理",
    "如何标定", "怎么标定", "怎么设置", "如何设置", "怎么用", "如何用",
    "有哪些", "是什么样", "怎么区分", "如何区分", "怎么判断", "如何判断",
)

#: 数值 + 单位的通用形态（用于判断候选正文里是否真的给出了取值）。
_NUM_UNIT = re.compile(
    r"\d+(?:\.\d+)?\s*"
    r"(?:[a-zA-Z%°℃]{1,6}|个|条|根|点|次|米|秒|分钟|小时|天|年|欧|伏|安|瓦|牛|转)?"
)


def extract_dimensions(query: str) -> List[str]:
    """抽取查询里的属性维度（规范名列表，去重、长词优先）。"""
    q = str(query or "")
    if not q:
        return []
    found: List[Tuple[int, str]] = []
    for name, terms in _DIM_PATTERNS:
        for term in terms:
            pos = q.find(term)
            if pos >= 0:
                found.append((pos, name))
                break
    # 按出现位置排序，保持与问句一致的阅读顺序
    found.sort(key=lambda x: x[0])
    out: List[str] = []
    for _pos, name in found:
        if name not in out:
            out.append(name)
    return out


def is_value_question(query: str) -> bool:
    """是否为「问具体取值」的问句。"""
    q = str(query or "")
    if not q:
        return False
    return any(c in q for c in _VALUE_CUES)


def is_concept_question(query: str) -> bool:
    """是否为「问概念/原理/用法」的问句（此类不套用参数判据）。"""
    q = str(query or "")
    if not q:
        return False
    return any(c in q for c in _CONCEPT_CUES)


def candidate_text(hits: Sequence[Dict[str, Any]]) -> str:
    """把候选正文拼成小写文本（heading + body + title）。"""
    parts: List[str] = []
    for h in hits:
        parts.append(str(h.get("heading") or ""))
        parts.append(str(h.get("body_text") or h.get("body") or ""))
        parts.append(str(h.get("title") or ""))
    return " ".join(parts).lower()


#: 维度 -> 该维度在候选正文里的「覆盖线索」同义词组。
#: 判覆盖时不只看维度名本身，也接受等价说法，避免因措辞差异误判为未覆盖。
_COVER_SYNONYMS: Dict[str, Tuple[str, ...]] = {
    'max_value': ('最大', '最高', '峰值', '上限', '不超过', '最多'),
    'min_value': ('最小', '最低', '下限', '不少于', '至少'),
    'count_limit': ('数量', '个数', '条数', '根数', '点数', '通道', '接口', '从站', '站数'),
    'current': ('电流', '安', 'a)', 'ma', '毫安'),
    'voltage': ('电压', '伏', 'v)', '压降', 'mv'),
    'power': ('功率', '瓦', 'w)', 'mw'),
    'torque': ('扭矩', '力矩', '转矩', '牛米', 'nm', 'n·m'),
    'model': ('型号', 'model', '规格'),
    'alarm_code': ('报警', '故障码', '错误码', '代码'),
    'bandwidth': ('带宽', '采样', 'mhz', 'khz', 'ghz'),
    'time_span': ('寿命', '时长', '周期', '小时', '分钟', '秒', '天'),
    'count_times': ('次数', '次', '轮'),
    'unit_measure': ('单位',),
    'precision': ('精度', '误差', '分辨率'),
    'speed': ('转速', '速度', '节拍', 'rpm', '°/s'),
    'temperature': ('温度', '℃', '°c', '温升'),
    'dimension_size': ('线宽', '尺寸', '直径', '半径', '厚度', '长度', '距离', 'mm', 'cm'),
}


#: 维度线索周围的「取值窗口」：维度词前后各取多少字符来找数值。
_VALUE_WINDOW = 40


def _has_number_near(text: str, term: str, window: int = _VALUE_WINDOW) -> bool:
    """维度线索附近是否出现数值/取值表达。

    这是「覆盖」的必要条件：只看到「从站」「电流」这类名词不算回答，
    必须同时给出取值（数字+可选单位，或「不超过/至少」这类范围表达）。
    """
    t = str(text or "").lower()
    key = term.lower()
    start = 0
    while True:
        pos = t.find(key, start)
        if pos < 0:
            return False
        lo = max(0, pos - window)
        hi = min(len(t), pos + len(key) + window)
        seg = t[lo:hi]
        if _NUM_UNIT.search(seg):
            return True
        # 范围/界限表达也算给出了取值约束
        if any(w in seg for w in ("不超过", "不少于", "至少", "最多", "以上", "以下",
                                  "以内", "范围", "≤", "≥", "<", ">")):
            return True
        start = pos + 1


#: 数量类维度的**专属**覆盖规则：必须出现「数量 + 计量词」或「上限为 N」这类表达。
#: 反例（不得判覆盖）：「从站电压为 24V」—— 有「从站」和数字，但说的是电压不是数量。
_COUNT_UNIT = re.compile(
    r"(?:数量|个数|条数|根数|点数|通道数|接口数|从站数|站数)\s*"
    r"(?:上限|下限|最多|至少|为|是|约|不超过)?\s*\d+"
    r"|\d+\s*(?:个|条|根|点|路|通道|站|轴)"
)

#: 计算型问法：问「怎么算/怎么求」而不是「取值是多少」，不套用参数判据。
_CALC_CUES: Tuple[str, ...] = (
    "怎么算", "如何算", "怎么计算", "如何计算", "按多少算", "怎么求",
    "如何求", "怎么推导", "如何推导", "怎么选", "如何选", "怎么配",
)


def is_calculation_question(query: str) -> bool:
    """是否为「计算/选型」类问法（此类不套用参数取值判据）。"""
    q = str(query or "")
    return any(c in q for c in _CALC_CUES)


def dimension_covered(dim: str, text: str) -> bool:
    """候选正文是否**真正覆盖**某个维度。

    覆盖 = 维度线索出现 **且** 该线索附近有数值/取值表达。
    只出现名词（如「支持多种从站设备」）不算覆盖 —— 那回答不了「上限是多少」。
    """
    t = str(text or "").lower()
    if not t:
        return False
    if dim == "count_limit":
        # 数量维度只认数量表达，避免「从站电压 24V」被误判为覆盖
        return bool(_COUNT_UNIT.search(t))
    for syn in _COVER_SYNONYMS.get(dim, ()):
        s = syn.lower()
        if not s or s not in t:
            continue
        if _has_number_near(t, s):
            return True
    return False


def evaluate(query: str, hits: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """参数级证据充分性判定（纯函数，不做拒答之外的任何决策）。

    返回：
      applies      —— 本层是否适用。False 时调用方必须完全跳过（旧行为）。
      dimensions   —— 抽到的维度
      covered      —— 已被候选覆盖的维度
      missing      —— 未被覆盖的维度
      pass         —— 是否通过（applies=False 时恒为 True）
      reason       —— 不通过时的证据码（DIMENSION_NOT_IN_CANDIDATES）

    适用条件（三者同时满足才启用，避免过度保守）：
      1) 抽到了至少一个属性维度；
      2) 是「问值型」问句（问具体取值/范围）；
      3) 不是「概念问型」问句（问是什么/为什么/怎么用）。
    这三条就是「拦 EtherCAT 数量上限、不拦『示教器是什么』」的判据本身。
    """
    q = str(query or '')
    dims = extract_dimensions(q)
    value_q = is_value_question(q)
    concept_q = is_concept_question(q)
    calc_q = is_calculation_question(q)
    applies = bool(dims) and value_q and not concept_q and not calc_q

    base = {
        'applies': applies,
        'dimensions': dims,
        'is_value_question': value_q,
        'is_concept_question': concept_q,
        'is_calculation_question': calc_q,
        'covered': [],
        'missing': [],
        'pass': True,
        'reason': NOT_APPLICABLE,
    }
    if not applies:
        return base

    text = candidate_text(hits)
    if not text:
        # 没有候选正文可查：不归本层管（由上游 NO_CANDIDATES 处理）
        base['applies'] = False
        return base

    core, mod = split_dimensions(dims)
    base['core_dimensions'] = core
    base['modifier_dimensions'] = mod
    # 覆盖判定只看核心维度（属性本体）。修饰维度（最大/最小）是程度限定，
    # 不能独立证明证据回答了问题：「最大负载 6kg」不能回答「最大扭矩」。
    check_dims = core if core else mod
    covered = [d for d in check_dims if dimension_covered(d, text)]
    missing = [d for d in check_dims if d not in covered]
    base['covered'] = covered
    base['missing'] = missing
    base['checked_dimensions'] = check_dims
    # 核心维度必须**全部**覆盖才放行。
    if check_dims and not missing:
        base['pass'] = True
        base['reason'] = 'DIMENSION_COVERED'
    else:
        base['pass'] = False
        base['reason'] = DIM_NOT_IN_CANDIDATES
    return base


__all__ = [
    'DIM_CHECK_ENV', 'NOT_APPLICABLE', 'DIM_NOT_IN_CANDIDATES',
    'is_enabled', 'extract_dimensions', 'is_value_question',
    'CORE_DIMENSIONS', 'MODIFIER_DIMENSIONS', 'split_dimensions',
    'is_concept_question', 'is_calculation_question', 'candidate_text', 'dimension_covered', 'evaluate',
]
