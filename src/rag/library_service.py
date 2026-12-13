"""真实教学资产库 RAG 服务（RAG-REAL-DEFAULT-01）。

把 assets/real/library.db 接进 Agent 主图里实际执行知识检索的节点：
build_graph(rag_service=...) 注入的就是本类的实例。它和 CourseRAGService
是**鸭子类型**关系（search / verify_citations 同名同签名），所以
src/agent/nodes.py、AgentState、图节点集合、条件边全部不用改一个字。

为什么返回普通 dict 而不是 pydantic 模型
    src/rag/models.py 的 Citation / SearchResult 是 ConfigDict(extra="forbid")，
    塞不进「文档 ID / 原始来源路径 / 检索副本路径 / 页码 / 图片 ID / 是否转换
    副本」这些溯源字段。改 models.py 会动到既有契约面；这里用 plain dict，
    nodes.py 的 _as_field() 本来就同时支持 dict 和 pydantic 对象，零改动。

安全边界（本类自己再做一遍，不依赖调用方）
    * FILTER BEFORE RANK：SQL WHERE 先卡 sensitive_status='SAFE' +
      extract_status='indexed' + 5 个已授权来源根，再 ORDER BY bm25。
      NEEDS_REVIEW / BLOCKED / 未检查 / unsupported / 未授权根 一律进不来。
    * 冻结的 task_version 闸门：复用 CourseRAGService.derive_allowed_task_versions()
      （由 TrustedContext.class_scope_ids 推导，服务端注入），客户端无法放宽。
    * 不接受任何客户端 course / scope / class / user 参数：方法签名只有
      query / task_version_id / top_k，task_version_id 来自服务端注入的 state。
    * 只读 SELECT；不向外部模型发送原始文档或图片字节。
    * 绝不因为「真实库没命中 / 不可用」而回退到合成语料。

为什么不用 Library.search_contexts()
    它的 score_context() 覆盖率门 need=max(1,int(len(tokens)*0.5+0.5)) 会把
    「那第二步怎么理解」这类查询的 SAFE 命中全过滤掉（实测 0 命中），会让默认
    真实库的知识查询退化成拒答、砸掉既有回归。这里直接走 FTS5 BM25 + 上下文
    JOIN，SQL 里就完成授权过滤，行为确定、可回查。
"""

# ---------------------------------------------------------------------------
# V2-R22C7 / W6-2：配置解析已平移到 library_units/config.py。
#
# 下面这些名字**原样再导出**：既有测试与脚本直接 import 它们
# （from src.rag.library_service import DEFAULT_CANDIDATE_K 等），
# 因此导入面必须逐字节不变。
# ---------------------------------------------------------------------------
from __future__ import annotations

import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import _UNIT_KEY, _fts_query, scope_conditions
from src.library.provenance import (conversion_title, provenance_from_row,
                                    unit_locator)

# 与 src/api/library_api.py 的 DEFAULT_DB 一致；app 总是显式传 db_path，
# 这里只给「单独 new 一个服务」的场景一个同源默认值。
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

CHUNK_PREFIX = "REAL-"

from src.rag.library_units import config as _CFG
from src.rag.library_units.config import (  # noqa: F401  (re-export)
    ANSWER_CITATION_K,
    DEFAULT_ANSWER_CITATION_K,
    DEFAULT_CANDIDATE_K,
    DEFAULT_EXCLUDE_ARCHIVE,
    DEFAULT_QUERY_MODE,
    DEFAULT_REQUIRE_PUBLISHED_TASK,
    DEFAULT_STUDENT_QA_ONLY,
    ENV_ANSWER_CITATION_K,
    ENV_CANDIDATE_K,
    ENV_EXCLUDE_ARCHIVE,
    ENV_QUERY_MODE,
    ENV_REQUIRE_PUBLISHED_TASK,
    ENV_STUDENT_QA_ONLY,
    VALID_ANSWER_CITATION_KS,
    VALID_CANDIDATE_KS,
    VALID_QUERY_MODES,
    resolve_answer_citation_k,
    resolve_candidate_k,
    resolve_exclude_archive,
    resolve_query_mode,
    resolve_require_published_task,
    resolve_student_qa_only,
)

from src.rag.library_units import citation as _CIT
from src.rag.library_units import evidence as _EVI
from src.rag.library_units import publish_gate as _GATE
from src.rag.library_units import scope_sql as _SCOPE


def _query_fn_for_mode(mode: str):
    """返回该模式对应的 (expr, tokens) 生成器。baseline 字节级不变。

    "multipath" 的单路生成器取 baseline：多路召回在 _search_multipath() 内部
    同时跑 baseline 与 improved 两路，这里的返回值只作为「单路兜底/占位」，
    不影响融合结果。
    """
    if mode == "improved":
        from src.rag.retrieval import build_fts_query
        return build_fts_query
    # baseline / multipath（含任何已校验的未知路径兜底）-> 原版 OR-of-bigrams
    return _fts_query


# BM25 + 授权过滤（FILTER BEFORE RANK）+ 上下文回查，一条 SQL 完成。
# _SQL 拆成「锚点前 + 排序锚点」两段常量再拼回 _SQL，只为了一件事：
# 带 scope 时能确定地把授权片段插进 order by 之前，而不依赖 str.replace。
# 用 replace 是 fail-open 的——一旦锚点失配，replace 静默返回原文，空 scope
# 就会退化成「不过滤」且没有任何报错（teammate-c 的审查已实测复现）。
# 拆成常量后，注入点是语法结构本身，失配不再可能。
_SQL_HEAD = (
    "select f.doc_id, f.unit_index, "
    " d.source_root, d.rel_path, d.abs_path, d.ext, d.file_class, d.title,"
    " d.course_code, d.course_name, d.sensitive_status, d.extract_status,"
    " d.warnings, d.slide_count, d.page_count,"
    " c.unit_kind, c.heading, c.section, c.body_text, c.notes_text,"
    " c.prev_heading, c.next_heading,"
    " bm25(assets_fts) as rank "
    "from assets_fts f "
    "join documents d on d.doc_id=f.doc_id "
    "join contexts c on c.doc_id=f.doc_id and c.unit_index=f.unit_index "
    "where assets_fts match ? "
    "  and d.sensitive_status='SAFE' "
    "  and d.extract_status='indexed' "
    "  and d.source_root in (" + ",".join("?" for _ in AUTHORIZED_ROOTS) + ") "
)

# scope 片段必须插在 bm25 排序之前（FILTER BEFORE RANK）。_SQL 本身保持原样
# （零 scope 调用仍执行与今日字节级相同的语句），带 scope 时插进 _SQL_HEAD 与
# 本锚点之间。断言两者拼回的就是今天的 _SQL，常量漂移会当场炸而不是静默放宽。
_SQL_ORDER_ANCHOR = "order by bm25(assets_fts) limit ?"
_SQL = _SQL_HEAD + _SQL_ORDER_ANCHOR
# 结构性保证：锚点唯一且确实在尾部，否则下面的拼装点是错的。宁可 import 期炸，
# 也不要在运行时静默返回一条没有授权条件的 SQL。
assert _SQL_ORDER_ANCHOR not in _SQL_HEAD, "_SQL_ORDER_ANCHOR must appear exactly once"
assert _SQL.endswith(_SQL_ORDER_ANCHOR), "_SQL must end with the order-by anchor"



# ---------------------------------------------------------------------------
# V2-R22C7 / W6-2：授权渲染已平移到 library_units/scope_sql.py。
#
# 保留同名薄转发，原因有二：
#   1) 6 个既有测试直接 import _scoped_sql / _scope_is_unfiltered；
#   2) _SQL_HEAD / _SQL_ORDER_ANCHOR 必须留在**本文件**供 gate05 的 AST
#      静态审查解析，所以转发时把它们显式传进去 —— 授权 SQL 的真正来源
#      仍然是本文件里的常量。
# ---------------------------------------------------------------------------
def _scope_contract_version(scope) -> Optional[str]:
    """契约版本常量（纯观测，不参与放行判断）。"""
    return _SCOPE.scope_contract_version(scope)


def _scoped_sql(scope, exclude_archive: bool = False,
                student_qa_only: bool = False):
    """把 MaterialScope 渲染进 _SQL 本体（实现见 library_units/scope_sql.py）。"""
    return _SCOPE.scoped_sql(
        scope, exclude_archive=exclude_archive, student_qa_only=student_qa_only,
        sql_head=_SQL_HEAD, sql_order_anchor=_SQL_ORDER_ANCHOR)


def _scope_is_unfiltered(scope) -> bool:
    """R3: 全库基线只认 scope_conditions 的 ("", []) 渲染结果。"""
    return _SCOPE.scope_is_unfiltered(scope)


# ---------------------------------------------------------------------------
# R22C8：**唯一的 SQL 构造入口**（单路与多路共用）
#
# 缺陷（R22C7 审计发现）：单路路径调用 _scoped_sql 时传了
# exclude_archive / student_qa_only，而多路路径的 _route_rows 只传了
# scope —— 两个业务过滤开关在多路分支里被静默丢弃。后果：开启
# V2_RAG_EXCLUDE_ARCHIVE 或 V2_RAG_STUDENT_QA_ONLY 时，multipath 仍然能
# 召回 archive / staff_only 资料并最终进入 citations。
#
# 修法：不额外引入"记得传参"的约定，而是让**两条路径都只走这一个函数**，
# 由服务实例自己的开关决定过滤。这样"忘记传参"在结构上不再可能发生 ——
# 与 _SQL 用常量插装而不是 str.replace 是同一个思路：把正确性编码进结构。
# ---------------------------------------------------------------------------
def scoped_sql_for(svc, scope=None) -> Tuple[str, List[Any]]:
    """按**服务实例当前的开关**渲染检索 SQL（单路/多路共用，唯一入口）。

    scope 缺省时取 svc.material_scope —— 调用方不再需要记得传授权范围，
    更不能"少传一个参数"就绕过过滤。
    """
    return _scoped_sql(
        svc.material_scope if scope is None else scope,
        exclude_archive=bool(getattr(svc, "exclude_archive", False)),
        student_qa_only=bool(getattr(svc, "student_qa_only", False)))


class RealLibraryRAGService:
    """注入 Agent 主图的真实库检索服务；返回 plain dict，零契约改动。"""


    def __init__(self, ctx: Any, db_path: Optional[str] = None, *,
                 material_scope: Any, query_mode: Optional[str] = None,
                 candidate_k: Any = None, answer_citation_k: Any = None,
                 evidence_select: Any = None, exclude_archive: Any = None,
                 student_qa_only: Any = None,
                 require_published_task: Any = None,
                 publish_registry: Any = None,
                 publish_registry_prefer: str = "core"):
        self.ctx = ctx
        # RAG-QUALITY-GATE-05：查询处理模式是**服务端配置**，默认 baseline。
        # 显式传 None 时回落到环境变量/默认值；未知值 fail closed（见 resolve_query_mode）。
        self.query_mode = resolve_query_mode(query_mode)
        self._query_fn = _query_fn_for_mode(self.query_mode)
        # multipath 是 query_mode 的一个取值；search() 的 multipath 参数未显式
        # 传入时跟随该默认值（显式传参仍优先，见 search 签名）。
        self._multipath_default = (self.query_mode == "multipath")
        # RAG-ROOT-CAUSE-03 / task-18：候选数是**服务端配置**，默认 3
        # （等于改造前 search() 的 top_k 默认值，保证默认行为逐字节一致）。
        # 未知值 fail closed（见 resolve_candidate_k）。
        self.candidate_k = resolve_candidate_k(candidate_k)
        # 最终答案引用数：独立配置，默认 3（与改造前一致）。
        # 灰度时设为 5/10，让候选扩容的召回收益真正落到 citations。
        self.answer_citation_k = resolve_answer_citation_k(answer_citation_k)
        # RAG-EVIDENCE-SELECTION-04 / Round 21-D：独立证据精选开关，默认关闭。
        #   * 关闭 -> 走原来的 raw_rows[:answer_citation_k] 纯排名截断，
        #             行为与改造前**逐字节一致**（单变量保证）；
        #   * 开启 -> 先用需求闸门 + 覆盖度打分在「判据已认可的候选」内部精选，
        #             再输出。输出条数上限仍是 answer_citation_k（不放大引用数）。
        # 未知取值 fail closed（见 evidence_select.resolve_evidence_select）。
        from src.rag.evidence_select import resolve_evidence_select
        self.evidence_select_enabled = resolve_evidence_select(evidence_select)
        # Round 21-E：业务用途隔离（默认关，未知值 fail closed）。
        self.exclude_archive = resolve_exclude_archive(exclude_archive)
        # ROUND-21E / E-G12：默认关闭，行为与改造前一致（E-G18）。
        self.student_qa_only = resolve_student_qa_only(student_qa_only)
        # 最近一次精选的审计记录（只读观测面，不参与放行判断）。
        self.last_select: Optional[Dict[str, Any]] = None
        self.db_path = db_path or os.environ.get("V2_LIBRARY_DB") or DEFAULT_DB
        # RAG-AUTHZ-HARDEN-03：材料授权集合由调用方（服务端解析好的
        # MaterialScope）注入，本类**不自行解析、不自行放宽**。
        # material_scope 是**必填关键字**：不传在 Python 层面就构造不出来，
        # 「忘记注入授权」不再有语法出口。显式传 None 等价于空授权（0 命中），
        # 不再等于「不过滤全库」。离线维护工具必须显式传 internal_scope(...)。
        self.material_scope = material_scope
        # 复用冻结的权限推导（注册关系 + ctx），不重复建设、不改判定规则。
        # DELIVERY-01 / D6：这是**班级层**白名单（task_version -> class 注册关系），
        # 它回答的是「这个班有没有资格碰这个版本」，**不回答**「这个版本是否已发布」。
        # 发布资格由下面的 require_published_task 闸门单独负责，两者必须同时通过。
        from src.rag import CourseRAGService, build_syn_index
        self._allowed_task_versions = frozenset(
            CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions()
        )
        # DELIVERY-01 / D6：任务发布资格闸门（真实库 + 课次绑定问答）。
        # 默认 True = fail closed：课次绑定问答必须由 published_tasks 核实，
        # 查不到 / 表不存在 / 查询失败一律拒绝，绝不把「无法确定」当成「允许」。
        self.require_published_task = resolve_require_published_task(
            require_published_task)
        # V2-D02 / L1：发布记录只读查询器（**可注入**，统一权威数据源）。
        #
        # 修复前的问题：这里写死 PublishedTaskRegistry(self.db_path)，即只读
        # **资产库** assets/real/library.db 的 published_tasks。而 D-01 把教师
        # 发布写进**核心库**。两张表两个库、无同步机制 -> 教师新发布的任务
        # 在 RAG 侧永远查不到，学生被 fail-closed 拒绝。
        #
        # 现在的装配优先级（装配层决定，业务层只依赖接口）：
        #   1. publish_registry 显式注入 -> 用它（生产 = 核心库注册表，
        #      由 src/api/app.py 注入 CoreSessionPublishRegistry）
        #   2. 未注入 -> build_publish_registry(db_path=..., prefer=...)：
        #        prefer="core"（默认）但无 session_factory -> 资产库 sqlite
        #        （**既有测试与合成环境的兼容路径**，行为逐字节不变）
        #        prefer="asset" -> 强制资产库 sqlite
        #      两者都没有 -> UnavailablePublishRegistry（fail closed 且可诊断）
        #
        # 为什么保留资产库兼容路径：既有测试（tests/unit/_publish_fixture.py）
        # 在迷你库里建 published_tasks 表，直接用 db_path 构造本类；若强制
        # 只认核心库，这些测试会因"没有核心库"全部转红 —— 那不是修复而是回归。
        # 但生产装配**必须**注入核心库注册表，否则 L1 等于没修。
        from src.rag.publish_registry import build_publish_registry
        from src.rag.service import PublishedTaskRegistry
        if publish_registry is not None:
            self._publish_registry = publish_registry
        else:
            self._publish_registry = build_publish_registry(
                None, db_path=self.db_path, prefer=publish_registry_prefer)
        self._published_tasks = PublishedTaskRegistry(
            registry=self._publish_registry)
        # 最近一次发布资格判定（只读观测面，不参与放行判断）。
        self.last_publish_check: Optional[Dict[str, Any]] = None
        # V2-D02 / L1：最近一次**第 1 层**班级白名单判定（只读观测面）。
        # 为什么需要它：修复前第 1 层白名单来自合成语料，新发布任务在这里
        # 就被拦下，而外部只能看到"FAIL_AUTHZ"，无法区分是"别班"还是
        # "根本没进白名单"。这个字段让 Agent C 能独立证明"新任务确实过了第 1 层"
        # （decision == "real_publish"）。
        self.last_layer1_check: Optional[Dict[str, Any]] = None
        # 供 HTTP 层做有界的真实引用回查展示（不是新的 AgentState 字段）。
        self.last_search: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ #
    # RAG-EVIDENCE-SELECTION-04：独立证据精选阶段的入口（**仅此一处 hook**）
    # ------------------------------------------------------------------ #
    def _select_rows(self, query: str,
                     rows: List[Any]) -> List[Any]:
        """决定「判据已认可的候选」里哪几条成为答案引用。

        **设计选择（任务书要求讲清）**：精选是**替代**引用截断，不是叠加。
          * 关闭（默认）：rows[:answer_citation_k]，即原来的纯排名截断，
            逐字节不变；
          * 开启：在 rows 内部按「问句实际要求的实体/属性/限定条件/数值单位」
            精选，仍最多输出 answer_citation_k 条。
        为什么替代而不是叠加：叠加会变成「先砍到 3 再精选 3」，等于没精选
        （这正是 Round 21-C 的教训：候选扩了但被引用数截断吃掉收益）。
        为什么上限仍是 answer_citation_k：精选解决「选哪几条」，
        answer_citation_k 解决「最多几条」，两者正交，不能互相顶替；
        否则会绕过 D-G7（平均引用数 ≤ 4）的成本约束。

        任何异常都退回原顺序截断：精选失败绝不允许改变召回与拒答行为。
        """
        items = list(rows or [])
        if not self.evidence_select_enabled:
            return items[:self.answer_citation_k]
        try:
            from src.rag import evidence_select as _ES
            sel = _ES.select_evidence(query, items, k=self.answer_citation_k)
            self.last_select = sel
            chosen = list(sel.get("selected") or [])
            return chosen[:self.answer_citation_k]
        except Exception:  # noqa: BLE001 - 精选失败不得影响既有召回/拒答
            self.last_select = None
            return items[:self.answer_citation_k]

    # ------------------------------------------------------------------ #
    def _scope_empty(self) -> bool:
        """本次检索是否必须直接返回 0 命中（fail closed）。

        V2-R22C7：实现平移到 library_units/scope_sql.py（判定口径未变：
        与 scope_conditions 渲染结果**严格同源**，伪造的 internal 对象
        渲染出 "and 0 " 因此照样被判为空）。
        """
        return _SCOPE.scope_empty(self.material_scope)

    def _authz_reason(self) -> str:
        """人读的授权观测说明；只做证据，不参与放行（实现见 scope_sql）。"""
        return _SCOPE.authz_reason(self.material_scope)

    def available(self) -> bool:
        return os.path.exists(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        if not self.available():
            raise ContractError(
                FailCode.FAIL_DB,
                "真实教学资产库不可用（未找到 %s）；已停止知识检索，"
                "不会改用合成资料冒充真实引用。" % self.db_path,
                detail={"db_path": self.db_path, "library_available": False},
            )
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        return con

    # ------------------------------------------------------------------ #
    # 第 1 层：班级层白名单（V2-D02 / L1 修复）
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # V2-R22C7 / W6-2：两层授权闸门已平移到 library_units/publish_gate.py。
    #
    # 保留方法形态（而不是改成纯函数调用），因为既有测试与 app 层直接读取
    # self.last_layer1_check / self.last_publish_check 这两个观测面；用显式
    # 传入 self 的方式实现，既能拆文件又能保持状态语义一模一样。
    # ------------------------------------------------------------------ #
    def _layer1_decide(self, task_version_id: str) -> str:
        """决定第 1 层结论，并写入 last_layer1_check（实现见 publish_gate）。"""
        return _GATE.layer1_decide(self, task_version_id)

    def _registry_diagnosis(self) -> Dict[str, Any]:
        """注册表诊断信息（只读观测面，不参与放行判断）。"""
        return _GATE.registry_diagnosis(self)

    def _authorize(self, task_version_id: str) -> None:
        """两层闸门，缺一不可（D6 / L1）。实现见 publish_gate。"""
        return _GATE.authorize(self, task_version_id)

    def _authorize_published(self, task_version_id: str) -> None:
        """第 2 层：真实发布记录资格（D6 闸门）。实现见 publish_gate。"""
        return _GATE.authorize_published(self, task_version_id)


    # ------------------------------------------------------------------ #
    def search(self, query: str, task_version_id: str,
               top_k: Optional[int] = None, *,
               multipath: Optional[bool] = None,
               fusion: Optional[str] = None) -> Dict[str, Any]:
        """FTS5 BM25 检索真实 SAFE 课件片段；返回可逐条回查的 citations。

        top_k（RAG-ROOT-CAUSE-03 / task-18）：
          None（默认）-> 用服务端配置 `self.candidate_k`（默认 3，与改造前一致）；
          显式传整数 -> 优先使用（保留向后兼容，供实验/测试指定）。
          **候选数 ≠ 引用数**：判据放行后 citations 可能远少于候选数。

        multipath（RAG-RETRIEVAL-ROUTING-06，默认 False）：
          False -> 原有单路路径（baseline / improved 语义逐字节不变）；
          True  -> 显式开启两路召回 + 可解释融合 + 同页去重 + 有依据拒答，
                   供 Lead 灰度接入，不改变任何授权 / SAFE / provenance 口径。
        """
        self._authorize(task_version_id)
        # 候选数：显式传参优先，否则读服务端配置（默认 3）。
        # 改造前签名是 top_k: int = 3，默认值等价，故默认行为逐字节不变。
        if top_k is None:
            top_k = self.candidate_k
        top_k = int(top_k)
        q = str(query or "")
        # multipath 未显式传入（None）时跟随 query_mode：
        #   query_mode == "multipath" -> 开启多路召回；其余模式 -> 单路（逐字节不变）。
        # 显式传 True/False 永远优先，便于灰度开关与 A/B 测试。
        if multipath is None:
            multipath = bool(getattr(self, "_multipath_default", False))
        # fusion 未显式指定时跟随 src.rag.retrieval.DEFAULT_FUSION（由对照实验
        # 决定为 RRF）。显式传 "union_bm25" 仍可做 A/B 退化对照。
        if fusion is None:
            from src.rag.retrieval import DEFAULT_FUSION
            fusion = DEFAULT_FUSION
        citations: List[Dict[str, Any]] = []
        extra_obs: Dict[str, Any] = {"rag_multipath": bool(multipath),
                                     "rag_fusion": str(fusion),
                                     # RAG-EVIDENCE-SELECTION-04：精选开关状态
                                     # （只读观测，不参与任何放行判断）。
                                     "evidence_select": bool(
                                         self.evidence_select_enabled),
                                     # Round 21-E：业务用途隔离状态（只读）
                                     "exclude_archive": bool(
                                         self.exclude_archive),
                                     # 三个数必须分开暴露（task-18 硬要求）：
                                     #   candidate_k  = 配置的候选数
                                     #   n_candidates = 实际送进判据的条数
                                     #   n_citations  = 判据放行后的引用数
                                     "candidate_k": int(top_k),
                                     "answer_citation_k": int(
                                         self.answer_citation_k),
                                     "n_candidates": 0,
                                     "n_citations": 0,
                                     # 候选的 chunk_id 列表（只读观测面，不参与判定）。
                                     # 用于区分两个不同的召回口径：
                                     #   raw_candidate_recall          = GT ∈ candidate_ids
                                     #   post_abstention_evidence_recall = GT ∈ citations
                                     # 两者差值 = 「召回到但被引用上限截断」的数量。
                                     "candidate_ids": []}
        # 本次检索的证据判定（两档 reason 的来源；不拒答时为 HAS_EVIDENCE）。
        self._abstain_reason = ""

        if multipath:
            citations, extra_obs = self._search_multipath(q, top_k, fusion,
                                                          extra_obs)
        else:
            # ---- 原有单路路径：召回语义逐字节保持 GATE-05 ----
            expr, _ = self._query_fn(q)
            seen = set()
            if self._scope_empty():
                # fail closed：显式空授权集合，连库都不打开（避免「查一下再说」）。
                expr = ""
            if expr:
                con = self._connect()
                try:
                    # R22C8：与多路共用同一个 SQL 构造入口（开关由实例决定）。
                    sql, scope_params = scoped_sql_for(self)
                    params: List[Any] = [expr, *AUTHORIZED_ROOTS, *scope_params,
                                         max(int(top_k) * 4, 20)]
                    raw_rows: List[sqlite3.Row] = []
                    for r in con.execute(sql, params).fetchall():
                        key = (r["doc_id"], r["unit_index"])
                        if key in seen:
                            continue
                        seen.add(key)
                        raw_rows.append(r)
                        if len(raw_rows) >= max(1, int(top_k)):
                            break
                    # 实际送进判据的条数（候选不足 top_k 时会更少）
                    extra_obs["n_candidates"] = len(raw_rows)
                    # 候选的 chunk_id 列表（只读观测：判据放行前就记录，
                    # 因此能反映「原始检索候选」而非「最终引用」）
                    extra_obs["candidate_ids"] = [
                        "%s%s-%s" % (CHUNK_PREFIX, r["doc_id"],
                                     int(r["unit_index"]))
                        for r in raw_rows]
                    # RAG-TRUST-RELEASE-07 / P1：拒答判定**同源**。
                    # baseline 与 multipath 调用同一个 assess_evidence()，
                    # 不允许「有命中就当成有依据」。
                    # 关键约束：判定为「不拒答」时 citations 与修复前逐字节一致
                    # （下面这段只是在已有候选上做判定，不改召回顺序/条数）。
                    from src.rag import retrieval as _RET
                    _plan = _RET.build_multipath_plan(q)
                    _verdict = _RET.assess_evidence(
                        q, [dict(r) for r in raw_rows], plan=_plan,
                        corpus_df=self._evidence_df_probe(con),
                        corpus_units=self._corpus_units(con))
                    extra_obs["rag_multipath_abstain"] = _verdict
                    if _verdict.get("abstain"):
                        # 只在拒答时清空引用；reason 由 service 层统一给出。
                        citations = []
                        self._abstain_reason = str(_verdict.get("reason") or "")
                        raw_rows = []
                    # 候选数（candidate_k）与答案引用数（answer_citation_k）分离：
                    # 判据看到全部候选，但**只有判据放行后的前 answer_citation_k 条**
                    # 成为答案引用。默认 3（与改造前一致）；灰度可设 5/10 让召回收益
                    # 真正落到 citations（Round 21-C 裁决）。
                    # 注意：被拒答时 raw_rows 已被清空，所以这里取到的都是判据认可的。
                    # RAG-EVIDENCE-SELECTION-04：开关关闭时 _select_rows 就是
                    # rows[:answer_citation_k]（逐字节不变）；开启时才在候选内部精选。
                    for r in self._select_rows(q, raw_rows):
                        citations.append(self._citation(con, r))
                finally:
                    con.close()

        result = {
            "query": q,
            "task_version_id": task_version_id,
            "citations": citations,
            "resolved": bool(citations),
            # 可审计 reason：不拒答=OK；拒答时给出两档之一
            # （NO_AUTHORIZED_EVIDENCE / INSUFFICIENT_EVIDENCE）。
            "reason": ("OK" if citations else
                       (self._abstain_reason or "NO_AUTHORIZED_EVIDENCE")),
            "data_source": "real_teaching_library" if citations else "none",
            "rag_source": "library",
            # 完整溯源清单，HTTP 层据此给出有界的 rag_citations。
            "rag_provenance": [dict(c) for c in citations],
            # 只读观测面（RAG-REAL-AUTHZ-02）：证明本次检索到底按什么授权跑的。
            # 这些字段**不参与任何放行判断**，只做证据/审计；改动它们不能放宽访问。
            "authz_enforced": self.material_scope is not None,
            "authz_scope": (self.material_scope.to_dict()
                            if hasattr(self.material_scope, "to_dict")
                            else None) if self.material_scope is not None else None,
            "authz_contract_version": _scope_contract_version(self.material_scope),
            "authz_reason": self._authz_reason(),
            # DELIVERY-01 / D6：发布资格判定（只读观测面，不参与放行判断——
            # 放行早已在 _authorize_published 里完成，这里只是把它如实报告出来）。
            "rag_publish_check": dict(self.last_publish_check or {}),
            "rag_require_published_task": bool(self.require_published_task),
            # RAG-QUALITY-GATE-05：观测面，证明本次用的是哪个查询处理模式。
            # 纯证据，不参与任何放行判断。
            "rag_query_mode": self.query_mode,
        }
        # 判据放行后进入 citations 的条数（**不是候选数**）。
        # 这是本轮审计强调的关键区分：n_candidates ≠ n_citations。
        extra_obs["n_citations"] = len(citations)
        result.update(extra_obs)
        self.last_search = result
        return result

    # ------------------------------------------------------------------ #
    def _route_rows(self, con: sqlite3.Connection, expr: str,
                    scope_params: List[Any], limit: int) -> List[Dict[str, Any]]:
        """跑一路 FTS5（同一条授权/SAFE SQL），把行转成融合所需的候选 dict。

        只 SELECT 既有 SQL 已有的列；不新增、不放宽任何 WHERE 条件。
        """
        # R22C8：**修复点**。改造前这里只传 scope，丢掉了两个业务过滤开关；
        # 现在与单路走同一个入口，开关由实例决定。
        sql, _ = scoped_sql_for(self)
        params: List[Any] = [expr, *AUTHORIZED_ROOTS, *scope_params, limit]
        rows = con.execute(sql, params).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["chunk_id"] = "%s%s-%s" % (CHUNK_PREFIX, d["doc_id"],
                                         int(d["unit_index"]))
            out.append(d)
        return out

    # ------------------------------------------------------------------ #
    # RAG-TRUST-RELEASE-07 / task-1：证据充分性判据（baseline 与 multipath 同源）
    # ------------------------------------------------------------------ #


    # ------------------------------------------------------------------ #
    # V2-R22C7 / W6-2：授权语料探针已平移到 library_units/evidence.py。
    # 口径与检索 SQL 同源（SAFE + indexed + 授权根 + material_scope）。
    # ------------------------------------------------------------------ #
    def _corpus_df(self, con: sqlite3.Connection, token: str) -> int:
        """在**授权范围内**统计 token 的文档频率（DF）。"""
        return _EVI.corpus_df(self, con, token)

    def _corpus_units(self, con: sqlite3.Connection) -> int:
        """授权范围内的片段总数。"""
        return _EVI.corpus_units(self, con)

    def _evidence_df_probe(self, con: sqlite3.Connection):
        """返回可传给 assess_evidence(corpus_df=...) 的授权范围 DF 探针。"""
        return _EVI.evidence_df_probe(self, con)

    def _search_multipath(self, query: str, top_k: int, fusion: str,
                          obs: Dict[str, Any]) -> Tuple[List[Dict[str, Any]],
                                                        Dict[str, Any]]:
        """两路召回 + 融合 + 去重 + 有依据拒答（仅 multipath=True 时调用）。

        所有候选都来自 _scoped_sql（FILTER BEFORE RANK 的同一条 SQL），
        授权 / SAFE / source_root 过滤没有第二套口径。
        """
        from src.rag import retrieval as RET

        plan = RET.build_multipath_plan(query)
        obs = dict(obs)
        obs["rag_multipath_plan"] = RET.explain_multipath(query, fusion=fusion)

        # fail closed：空授权连库都不开（与单路路径一致）
        if self._scope_empty():
            obs["rag_multipath_abstain"] = {"abstain": True,
                                            "reason": "EMPTY_MATERIAL_SCOPE"}
            return [], obs

        k = max(1, int(top_k))
        limit = max(k * 6, 30)
        con = self._connect()
        try:
            # R22C8：与 _route_rows 同源渲染，参数与 SQL 条件必然配套。
            _, scope_params = scoped_sql_for(self)
            route_hits: Dict[str, List[Dict[str, Any]]] = {}
            for route in plan["routes"]:
                expr = route["expr"]
                if not expr:
                    route_hits[route["name"]] = []
                    continue
                route_hits[route["name"]] = self._route_rows(
                    con, expr, list(scope_params), limit)
            fused = RET.fuse_candidates(
                route_hits, fusion=fusion,
                exact_terms=plan["exact_match_terms"])
            dedup = RET.dedupe_candidates(fused["hits"])
            reps = dedup["representatives"]
            # 判据同源：授权范围 DF 探针 + assess_evidence（与 baseline 同一份逻辑）
            verdict = RET.assess_evidence(query, reps, plan=plan,
                                          corpus_df=self._evidence_df_probe(con),
                                          corpus_units=self._corpus_units(con))
            obs["rag_multipath_abstain"] = verdict
            obs["rag_multipath_dedupe"] = {
                "by_chunk_dropped": dedup["by_chunk_dropped"],
                "by_content_merged": dedup["by_content_merged"],
                "content_groups": dedup["content_groups"],
                "n_representatives": len(reps),
            }
            if verdict["abstain"]:
                # 与 baseline 同源：把两档 reason 透出给 service 层。
                self._abstain_reason = str(verdict.get("reason") or "")
                return [], obs

            citations: List[Dict[str, Any]] = []
            # 与单路分支一致：候选数 k 与答案引用数解耦，
            # 扩容只增加送进判据的候选，不放大答案引用条数。
            # RAG-EVIDENCE-SELECTION-04：同上，精选 hook 只在开关开启时生效。
            for h in self._select_rows(query, reps):
                # 用真实 doc_id/unit_index 回查完整 provenance（不改来源口径）
                row = con.execute(
                    "select f.doc_id, f.unit_index, "
                    " d.source_root, d.rel_path, d.abs_path, d.ext, d.file_class,"
                    " d.title, d.course_code, d.course_name, d.sensitive_status,"
                    " d.extract_status, d.warnings, d.slide_count, d.page_count,"
                    " c.unit_kind, c.heading, c.section, c.body_text, c.notes_text,"
                    " c.prev_heading, c.next_heading, "
                    " ? as rank "
                    "from documents d "
                    "join contexts c on c.doc_id=d.doc_id and c.unit_index=? "
                    "join assets_fts f on f.doc_id=d.doc_id and f.unit_index=c.unit_index "
                    "where d.doc_id=? and c.unit_index=? limit 1",
                    (float(h.get("best_bm25") or 0.0), int(h["unit_index"]),
                     str(h["doc_id"]), int(h["unit_index"]))).fetchone()
                if row is None:
                    # 极端兜底：候选来自 SQL 行，正常不会缺；缺失则跳过，不虚构
                    continue
                c = self._citation(con, row)
                # 观测字段（纯证据，不参与放行；保留内容组全部真实 doc_id）
                c["merged_from_count"] = int(h.get("merged_from_count") or 1)
                c["equivalent_doc_ids"] = list(h.get("equivalent_doc_ids") or [])
                c["retrieval_routes"] = list(h.get("routes") or [])
                c["fusion_score"] = float(h.get("fusion_score") or 0.0)
                c["exact_match"] = bool(h.get("exact_match"))
                citations.append(c)
            obs["rag_multipath_n_candidates"] = fused["n_candidates"]
            # 统一观测面：实际送进判据的代表数（去重后）
            obs["n_candidates"] = len(reps)
            # 候选 chunk_id 列表（只读观测，反映原始检索候选）
            obs["candidate_ids"] = [
                "%s%s-%s" % (CHUNK_PREFIX, h["doc_id"], int(h["unit_index"]))
                for h in reps]
            return citations, obs
        finally:
            con.close()



    # ------------------------------------------------------------------ #
    # V2-R22C7 / W6-2：引用生成与回查已平移到 library_units/citation.py。
    # ------------------------------------------------------------------ #
    def _citation(self, con: sqlite3.Connection, r: sqlite3.Row) -> Dict[str, Any]:
        """把一行库记录投影成可回查的 citation（实现见 citation.py）。"""
        return _CIT.build_citation(self, CHUNK_PREFIX, con, r)

    def _lookup_chunk(self, con: sqlite3.Connection, chunk_id: str) -> Optional[sqlite3.Row]:
        """按 REAL-<doc_id>-<unit_index> 回查；material_scope 与 _SQL 用同一个片段。"""
        return _CIT.lookup_chunk(self, CHUNK_PREFIX, con, chunk_id)

    def verify_citations(self, citation_ids: List[str]) -> Dict[str, Any]:
        """真实引用回查：每个 REAL-<doc_id>-<unit_index> 独立回读 SAFE 库行。

        伪造 / 不存在 / 非 SAFE / 未授权根 的 id 一律 NOT_FOUND_FABRICATED，
        all_resolved=False -> nodes.py 走「无已授权依据，不虚构来源」。
        """
        ids = list(citation_ids or [])
        per_id: Dict[str, str] = {}
        resolved_count = 0
        con = self._connect()
        try:
            for cid in ids:
                row = self._lookup_chunk(con, cid)
                if row is None:
                    per_id[str(cid)] = "NOT_FOUND_FABRICATED"
                else:
                    per_id[str(cid)] = "RESOLVED"
                    resolved_count += 1
        finally:
            con.close()
        all_resolved = bool(ids) and resolved_count == len(ids)
        return {
            "all_resolved": all_resolved,
            "per_id": per_id,
            "reason": "OK" if all_resolved else "UNRESOLVED_REAL_CITATIONS",
            "checked": len(ids),
            "resolved_count": resolved_count,
        }
