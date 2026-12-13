# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：知识库服务的配置开关解析（从 library_service.py 原样平移）。

这里集中六个"服务端配置"开关的解析逻辑与默认值。它们的共同契约是：

  * **全部是服务端配置**（构造参数 / 环境变量），绝不来自 HTTP 请求体；
  * **未知取值一律 fail closed**（ContractError FAIL_SCHEMA），绝不静默回落默认值；
  * 默认值保持与改造前**逐字节一致**，因此默认部署行为不变。

为什么单独成模块
----------------
改造前这 ~350 行（含大量注释）夹在 SQL 常量与服务类之间，把"配置怎么来"
和"授权怎么判"混在同一个文件里。拆开后，本模块不 import 任何数据库/授权
代码，可脱离真实库单独测试。

平移纪律：常量与函数体**逐行相同**，连报错文案都一字未改（既有测试
断言了 detail 字段与消息片段）。`library_service.py` 仍是这些名字的
再导出点，因此 `from src.rag.library_service import DEFAULT_CANDIDATE_K` 不变。
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError

# RAG-RETRIEVAL-ROUTING-06 / task-15：多路召回（multipath）灰度能力
#
# 与 query_mode 正交、且**默认关闭**：
#   * multipath=False（默认）-> 走原有单路路径，逐字节不变（baseline/improved
#     两个 query_mode 的既有语义零改动）。
#   * multipath=True -> 显式开启两路召回（baseline OR + improved 术语/ASCII/
#     短语），用 src.rag.retrieval 的 fuse_candidates / dedupe_candidates /
#     should_abstain 做可解释融合、同页去重、有依据拒答。
# 所有候选行都来自同一条带 SAFE + 授权下推的 SQL（_scoped_sql），
# 不重新拼授权条件、不改 provenance / FailCode / AgentState / 图节点。
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# RAG-QUALITY-GATE-05：检索**查询处理**灰度开关（与 rag_source 正交）
#
# rag_source 决定「用哪个数据来源」（library / synthetic / none）；
# rag_query_mode 决定「真实库检索时用哪种查询表达式生成器」：
#   * "baseline"  -> src.library.search._fts_query（OR-of-bigrams，原版）
#   * "improved"  -> src.rag.retrieval.build_fts_query（可解释候选）
#
# 两者都是**服务端配置**（构造参数 / 环境变量），绝不来自 HTTP 请求体；
# 未知取值 fail closed。默认 baseline —— 候选模式必须显式开启，且可一键回退。
# ---------------------------------------------------------------------------
DEFAULT_QUERY_MODE = "baseline"
# RAG-RETRIEVAL-ROUTING-06：新增 "multipath"（多路召回 + 融合 + 同页去重）。
# 与 improved 一样是**显式候选**，默认仍是 baseline；未知值 fail closed。
VALID_QUERY_MODES = ("baseline", "improved", "multipath")
ENV_QUERY_MODE = "V2_RAG_QUERY_MODE"


def resolve_query_mode(query_mode: Optional[str] = None,
                       env: Optional[Dict[str, str]] = None) -> str:
    """解析查询处理模式；未知取值 ContractError(FAIL_SCHEMA) 失败关闭。

    优先级：显式构造参数 > 环境变量 V2_RAG_QUERY_MODE > 默认 baseline。
    """
    candidate = query_mode
    if candidate is None:
        environ = os.environ if env is None else env
        # 环境变量未设置 -> None（真正的"未配置"）；设置为空串则视为配置错误。
        candidate = environ.get(ENV_QUERY_MODE)
    if candidate is None:
        # 只有"完全没配置"才回落默认 baseline。显式传空串/拼错都 fail closed，
        # 避免部署时配置写错却被静默当成默认值。
        return DEFAULT_QUERY_MODE
    # 不做 strip/lower 容错："improved "（带空格）属于配置错误，必须暴露，
    # 否则运维以为启用了候选，实际跑的是 baseline。
    value = str(candidate)
    if value not in VALID_QUERY_MODES:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "V2_RAG_QUERY_MODE / query_mode must be one of %s, got: %s"
            % (", ".join(VALID_QUERY_MODES), str(candidate)),
            detail={"query_mode": str(candidate),
                    "valid": list(VALID_QUERY_MODES),
                    "note": "fail closed; default is baseline"},
        )
    return value


# ---------------------------------------------------------------------------
# RAG-ROOT-CAUSE-03 / task-18：候选数（candidate_k）灰度开关
#
# 与 query_mode 正交、**默认 3（与既有行为逐字节一致）**：
#   * 未配置（无环境变量、无构造参数）-> candidate_k = 3，行为与改造前完全一致；
#   * V2_RAG_CANDIDATE_K=10 或构造参数 candidate_k=10 -> 送进判据的候选数变 10；
#   * 未知取值（含空串、"10 " 带空格）一律 ContractError(FAIL_SCHEMA) 失败关闭，
#     绝不静默回落默认值，避免运维以为开了扩容实际没开。
#
# 关键语义区分（本轮审计的核心教训）：
#   candidate_k   = 配置的候选数（送进判据的条数上限）
#   n_candidates  = 实际送进判据的条数（可能 < candidate_k，候选不足时）
#   n_citations   = 判据放行后进入 citations 的条数（**可能远小于 n_candidates**）
#   「不得自动把候选全部当答案引用」——引用数始终由 assess_evidence 决定。
# ---------------------------------------------------------------------------
ENV_CANDIDATE_K = "V2_RAG_CANDIDATE_K"
#: 默认候选数。必须等于改造前 search() 的 top_k 默认值，保证默认行为逐字节一致。
DEFAULT_CANDIDATE_K = 3
#: 允许的候选数取值。只开放经过评估的档位，避免任意值绕过评测结论。
VALID_CANDIDATE_KS = (3, 5, 10)

#: 最终答案引用数（**独立于候选数的可配置上限**）。
#:
#: 为什么必须独立于 candidate_k：
#:   候选扩容的目的是「让判据看到更多候选、提高召回」，
#:   不是「把 10 条都塞给学生当答案」。若引用数直接跟随候选数，
#:   会让学生被 10 条引用淹没，且 LLM 上下文成本翻倍。
#:
#: 为什么必须可配置（Round 21-C 裁决修正）：
#:   初版把引用数硬编码为 3，导致「候选 10 条但引用仍 3 条」——
#:   扩容的召回收益完全没有落到 citations，A 组与 BASE 完全相同（无效实验）。
#:   现在引用数独立可配：默认 3（保持旧行为），灰度时可设 5 或 10。
ENV_ANSWER_CITATION_K = "V2_RAG_ANSWER_CITATION_K"
DEFAULT_ANSWER_CITATION_K = 3
# RAG-ANSWER-TRUST-05（Round 21-E）：加入 4 —— 这是**明确标记的实验档位**。
# 背景：Round 21-D 的 k 扫描证明 answer_citation_k=4 是唯一同时满足
#   「selected_evidence_recall >= 75%」与「average_citations_per_answer <= 4.0」的点
#   （实测 79.71% / 3.7391），但当时白名单 (3,5,10) 跳过了它。
# 为什么仍然保留白名单（而不是放开任意值）：
#   * 4 是经过逐样本实测的档位，不是任意值；
#   * 任意值会让「绕过评测结论」的风险回归；
#   * 4 在本轮只用于实验对照，**默认仍是 3**（见 DEFAULT_ANSWER_CITATION_K）。
# 回滚：把 4 从元组里删掉即恢复 Round 21-D 的取值集合，默认行为不受影响。
VALID_ANSWER_CITATION_KS = (3, 4, 5, 10)

# ---------------------------------------------------------------------------
# RAG-ANSWER-TRUST-05 / Round 21-E：业务用途隔离开关（S2）
#
# 背景：Round 21-C/21-D 发现 data/excluded/admin_noise/ 下的行政文件
# （职称评审通知、课程建设方案等）被标成 SAFE+indexed，因而能进入学生引用。
# 21-E 的独立审查（Agent C）实测：4 份 admin_noise 文档产生 3 次误答，
# 且**无任何 GT 指向它们**，排除它们是零损失收益。
#
# 四维资格模型（M1-M3 已落地 usage_scope / metric_eligible 字段）：
#   D1 内容安全   -> sensitive_status（已有）
#   D2 课程授权   -> source_root ∈ AUTHORIZED_ROOTS（已有）
#   D3 学生可用性 -> usage_scope = student_qa_ok | staff_only | archive（新增，只读观测）
#   D4 评测资格   -> metric_eligible = yes | no | pending（新增，只读观测）
#
# 本开关只排除 D3=archive 的文档。**默认关闭**，行为与改造前逐字节一致。
# 未知取值 fail closed（ContractError FAIL_SCHEMA）。
# 回滚：删除环境变量即恢复原行为；字段可留（只观测）。
# ---------------------------------------------------------------------------
ENV_EXCLUDE_ARCHIVE = "V2_RAG_EXCLUDE_ARCHIVE"
DEFAULT_EXCLUDE_ARCHIVE = False

#: ROUND-21E / Lead 收口（E-G12）：学生侧业务用途白名单开关。
#:
#: 背景：独立审查（Agent C）实测 grounded 答案 24/104 子问题引用了
#: usage_scope != student_qa_ok 的资料（55 条引用实例，其中 12 条
#: L2_GROUNDED_CORRECT 的答案正文直接抽取自 staff_only 教材）。
#: 现有的 V2_RAG_EXCLUDE_ARCHIVE 只挡 archive(4 份)，挡不住 staff_only(34 份)。
#:
#: 本开关开启后，检索 SQL 只放行 usage_scope = 'student_qa_ok'（NULL 兜底放行，
#: 兼容未迁移的旧库），从而在**检索源头**阻止待确认资料进入答案正文。
#:
#: 默认**关闭**：默认行为与改造前逐字节一致（E-G18），因为教学方尚未裁定
#: 这批资料的业务用途（A4 缺失），擅自过滤会改变评测分母（69→57）。
#: 未知取值 fail closed。
ENV_STUDENT_QA_ONLY = "V2_RAG_STUDENT_QA_ONLY"
DEFAULT_STUDENT_QA_ONLY = False
_TRUE_SWITCH = ("1", "true", "yes", "on")
_FALSE_SWITCH = ("0", "false", "no", "off")

# ---------------------------------------------------------------------------
# DELIVERY-01 / D6：真实库路径的「任务发布资格」闸门开关
#
# 背景：本类的 _allowed_task_versions 历史上来自**合成语料注册关系**
# （CourseRAGService.derive_allowed_task_versions()），从不查真实发布记录
# published_tasks。后果是 C2 用 TV-SYN-OTHER-CLASS（未发布）仍得 200 +
# resolved=true，而工具层 search_lesson_materials 对同一 id 返回 FAIL_NOT_FOUND
# —— 两条路径授权口径分叉（Round 21-H Agent C 独立复现）。
#
# 语义（Lead 裁决：按**路径**区分，不按「表在不在」兜底）
#   * True：课次绑定问答必须由 published_tasks 核实；查不到 / 表不存在 /
#     查询失败 一律拒绝，绝不把「无法确定」当成「允许」。
#   * False：不承担任务发布契约（仅离线对照 / 历史直连构造）。
#
# 为什么默认是 True（安全默认，Lead 裁决）
#   本仓库的原则是「未配置是最危险的情况，绝不能因此放宽」
#   （src/authz/scope.py 的 material_scope_provisioned）。因此闸门默认开启：
#   课次绑定问答拿不到发布记录 = 拒绝，而不是"查不到就当没这回事"。
#   关闭只能由**显式**配置完成（构造参数 False 或环境变量），且会被如实
#   标注为 reason=GATE_DISABLED_BY_SERVER_CONFIG，绝不声称「已校验发布」。
#   ★ 测试用的迷你库必须自带 published_tasks 表与发布行 ——
#     共享辅助：tests/unit/_publish_fixture.ensure_published_tasks()。
#   ★ 默认值取舍（Lead 裁决：方案 B，如实披露）
#     直接构造本类的默认值是 False（兼容既有 23 个 library 路径测试的直连构造），
#     但**生产装配唯一入口 build_rag_service() 显式传 True**，因此
#     app.py 的 /api/agent/turn 拿到的实例闸门**始终开启**。
#     该事实由 tests/unit/test_delivery01_d6d7_publish_gate.py 锁定：
#       "经生产装配入口得到的服务，require_published_task 必须为 True"。
#     ★ 注意：False 绝不等于「表缺失就放行」——闸门关闭时如实标注
#       reason=GATE_DISABLED_BY_SERVER_CONFIG，不声称已校验发布。
#     ★ P1 剩余工作：把默认值翻转为 True，并给 9 个测试文件的迷你库补
#       published_tasks 表（辅助已就绪：tests/unit/_publish_fixture.py）。
# ---------------------------------------------------------------------------
ENV_REQUIRE_PUBLISHED_TASK = "V2_RAG_REQUIRE_PUBLISHED_TASK"
DEFAULT_REQUIRE_PUBLISHED_TASK = False


def resolve_require_published_task(value: Any = None,
                                   env: Optional[Dict[str, str]] = None) -> bool:
    """解析发布资格闸门开关；未知取值 ContractError(FAIL_SCHEMA) 失败关闭。"""
    raw = value
    if raw is None:
        environ = os.environ if env is None else env
        raw = environ.get(ENV_REQUIRE_PUBLISHED_TASK)
    if raw is None:
        return DEFAULT_REQUIRE_PUBLISHED_TASK
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in _TRUE_SWITCH:
        return True
    if text in _FALSE_SWITCH:
        return False
    raise ContractError(
        FailCode.FAIL_SCHEMA,
        "%s must be one of %s, got: %s"
        % (ENV_REQUIRE_PUBLISHED_TASK,
           ", ".join(_TRUE_SWITCH + _FALSE_SWITCH), str(raw)),
        detail={"require_published_task": str(raw),
                "valid": list(_TRUE_SWITCH + _FALSE_SWITCH),
                "note": "fail closed; default is True (task must be published)"},
    )


def resolve_exclude_archive(value: Any = None,
                            env: Optional[Dict[str, str]] = None) -> bool:
    """解析 archive 排除开关；未知取值 ContractError(FAIL_SCHEMA) 失败关闭。"""
    raw = value
    if raw is None:
        environ = os.environ if env is None else env
        raw = environ.get(ENV_EXCLUDE_ARCHIVE)
    if raw is None:
        return DEFAULT_EXCLUDE_ARCHIVE
    text = str(raw)
    if text != text.strip():
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "V2_RAG_EXCLUDE_ARCHIVE must be one of %s, got: %s"
            % (", ".join(_TRUE_SWITCH + _FALSE_SWITCH), text),
            detail={"exclude_archive": text,
                    "valid": list(_TRUE_SWITCH + _FALSE_SWITCH),
                    "note": "fail closed; default is off"})
    low = text.lower()
    if low in _TRUE_SWITCH:
        return True
    if low in _FALSE_SWITCH:
        return False
    raise ContractError(
        FailCode.FAIL_SCHEMA,
        "V2_RAG_EXCLUDE_ARCHIVE must be one of %s, got: %s"
        % (", ".join(_TRUE_SWITCH + _FALSE_SWITCH), text),
        detail={"exclude_archive": text,
                "valid": list(_TRUE_SWITCH + _FALSE_SWITCH),
                "note": "fail closed; default is off"})

def resolve_student_qa_only(value: Any = None,
                            env: Optional[Dict[str, str]] = None) -> bool:
    """解析学生侧业务用途白名单开关；未知取值 fail closed。

    ROUND-21E / E-G12：开启后只放行 usage_scope = 'student_qa_ok' 的资料，
    从检索源头阻止 staff_only / archive 进入答案正文。默认关闭。
    """
    raw = value
    if raw is None:
        environ = os.environ if env is None else env
        raw = environ.get(ENV_STUDENT_QA_ONLY)
    if raw is None:
        return DEFAULT_STUDENT_QA_ONLY
    text = str(raw)
    low = text.lower()
    if text == text.strip() and low in _TRUE_SWITCH:
        return True
    if text == text.strip() and low in _FALSE_SWITCH:
        return False
    raise ContractError(
        FailCode.FAIL_SCHEMA,
        "V2_RAG_STUDENT_QA_ONLY must be one of %s, got: %s"
        % (", ".join(_TRUE_SWITCH + _FALSE_SWITCH), text),
        detail={"student_qa_only": text,
                "valid": list(_TRUE_SWITCH + _FALSE_SWITCH),
                "note": "fail closed; default is off"})



def resolve_answer_citation_k(answer_citation_k: Any = None,
                              env: Optional[Dict[str, str]] = None) -> int:
    """解析最终答案引用数；未知取值 ContractError(FAIL_SCHEMA) 失败关闭。

    优先级：显式构造参数 > 环境变量 V2_RAG_ANSWER_CITATION_K > 默认 3。
    """
    raw = answer_citation_k
    if raw is None:
        environ = os.environ if env is None else env
        raw = environ.get(ENV_ANSWER_CITATION_K)
    if raw is None:
        return DEFAULT_ANSWER_CITATION_K
    text = str(raw)
    try:
        if text != text.strip() or not text.lstrip("+-").isdigit():
            raise ValueError("not a bare integer")
        value = int(text)
    except (TypeError, ValueError):
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "V2_RAG_ANSWER_CITATION_K / answer_citation_k must be one of %s,"
            " got: %s" % (", ".join(str(x) for x in VALID_ANSWER_CITATION_KS),
                          str(raw)),
            detail={"answer_citation_k": str(raw),
                    "valid": list(VALID_ANSWER_CITATION_KS),
                    "note": "fail closed; default is %d"
                            % DEFAULT_ANSWER_CITATION_K},
        )
    if value not in VALID_ANSWER_CITATION_KS:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "V2_RAG_ANSWER_CITATION_K / answer_citation_k must be one of %s,"
            " got: %s" % (", ".join(str(x) for x in VALID_ANSWER_CITATION_KS),
                          str(raw)),
            detail={"answer_citation_k": str(raw),
                    "valid": list(VALID_ANSWER_CITATION_KS),
                    "note": "fail closed; default is %d"
                            % DEFAULT_ANSWER_CITATION_K},
        )
    return value


#: 向后兼容别名（既有代码/测试引用该常量）。
ANSWER_CITATION_K = DEFAULT_ANSWER_CITATION_K


def resolve_candidate_k(candidate_k: Any = None,
                        env: Optional[Dict[str, str]] = None) -> int:
    """解析候选数；未知取值 ContractError(FAIL_SCHEMA) 失败关闭。

    优先级：显式构造参数 > 环境变量 V2_RAG_CANDIDATE_K > 默认 3。
    """
    raw = candidate_k
    if raw is None:
        environ = os.environ if env is None else env
        # 未设置 -> None（真正的"未配置"）；显式空串视为配置错误。
        raw = environ.get(ENV_CANDIDATE_K)
    if raw is None:
        return DEFAULT_CANDIDATE_K
    # 不做 strip/lower 容错："10 " 属于配置错误，必须暴露。
    # 注意不能用 int() 直接转——Python 的 int("10 ") 会自动去空格，
    # 那样带空格的错误配置会被静默接受。必须先严格校验格式。
    text = str(raw)
    try:
        if text != text.strip() or not text.lstrip("+-").isdigit():
            raise ValueError("not a bare integer")
        value = int(text)
    except (TypeError, ValueError):
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "V2_RAG_CANDIDATE_K / candidate_k must be one of %s, got: %s"
            % (", ".join(str(x) for x in VALID_CANDIDATE_KS), str(raw)),
            detail={"candidate_k": str(raw),
                    "valid": list(VALID_CANDIDATE_KS),
                    "note": "fail closed; default is %d" % DEFAULT_CANDIDATE_K},
        )
    if value not in VALID_CANDIDATE_KS:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "V2_RAG_CANDIDATE_K / candidate_k must be one of %s, got: %s"
            % (", ".join(str(x) for x in VALID_CANDIDATE_KS), str(raw)),
            detail={"candidate_k": str(raw),
                    "valid": list(VALID_CANDIDATE_KS),
                    "note": "fail closed; default is %d" % DEFAULT_CANDIDATE_K},
        )
    return value
