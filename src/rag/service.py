"""课程 RAG / Course RAG —— 检索服务（本地替代 / local substitute）。

业务问题：Agent 在回答学生实训提问前，必须拿到「已授权、版本正确、可回查」的
课程依据；回答里出现的每个 chunk_id 都要能被 verify_citations 逐个核实，
杜绝「模型编造来源」。本服务把三件事串成一条纯函数链（无 trace 副作用）：

  授权闸门 (TrustedContext，服务端注入)
      -> LexicalIndex BM25 过滤+排序 (FILTER BEFORE RANK)
          -> Citation 逐条回查 (.get) 校验授权/版本
              -> answer_with_evidence 只引用已 resolved 的 chunk_id

★ 本地替代声明 / LOCAL SUBSTITUTE ★
  检索为纯内存词法 BM25，非 embedding / 向量库；ctx 为合成 TrustedContext；
  语料 100% 合成。真实系统应替换为向量检索 + 真实会话身份，但「授权闸门 +
  引用回查 + 不虚构来源」的契约不变。SQLite/真实模型/生产 E2E 均未在此验证。

关键安全不变量：
  - task_version_id 必须落在「由 ctx.class_scope_ids 推导的 allowlist」内，
    否则显式抛 ContractError(FailCode.FAIL_AUTHZ)，绝不退化成误导性的 404 /
    NO_AUTHORIZED_EVIDENCE（即「不静默过滤」）。
  - 授权只取决于「任务版本-班级」的注册关系（task_version_scope_map），
    不取决于语料里是否恰好有片段；因此空语料仍通过闸门 -> NO_AUTHORIZED_EVIDENCE。
  - 零授权依据时 resolved=False / reason="NO_AUTHORIZED_EVIDENCE"，
    citations=[]，answer 不输出任何 chunk_id（NEVER fabricate）。
  - resolved=True 当且仅当每条引用都 .get() 成功、authorized=True、版本匹配。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.contracts import (
    ContractError,
    FailCode,
    TrustedContext,
    assert_no_identity_fields,
)

from .index import LexicalIndex
from .models import (
    Citation,
    CitationVerificationInput,
    CourseChunk,
    RAGSearchInput,
    SearchResult,
    strict_validate,
)

_NO_EVIDENCE_REASON = "NO_AUTHORIZED_EVIDENCE"
_NO_BASIS_MESSAGE = "无已授权依据，不虚构来源"
_RESOLVED_STATUS = "RESOLVED"

# --------------------------------------------------------------------------- #
# DELIVERY-01 / D6：问答类型区分 + 任务发布资格（published_tasks）
#
# 业务问题（D6，Round 21-H Agent C 独立发现）
#   真实库路径的授权白名单只来自「任务版本 -> 班级」的**注册关系**
#   （合成语料 SYN_CORPUS / 索引片段），从不查真实的任务发布记录
#   published_tasks。于是 C2 用 TV-SYN-OTHER-CLASS（published_tasks 中不存在）
#   检索得 200 + resolved=true，而工具层 search_lesson_materials 对同一 id
#   返回 FAIL_NOT_FOUND —— 两条路径授权口径分叉。
#
# 修复口径（Lead 裁决：按**路径**区分，绝不按「表在不在」兜底）
#   1. 两类问答必须有不同的资格判定路径，区分点是下面这个纯函数
#      classify_question_scope()，可独立单测：
#        * course_knowledge（普通课程知识问答，不带 task_version_id）
#          -> 只走 MaterialScope + SAFE + 班级课程授权，**不**查任务发布记录；
#        * lesson_bound（课次绑定问答，带 task_version_id）
#          -> 在上述三层之上**再加** published_tasks 资格判定。
#   2. 课次绑定问答的资格来自真实发布记录；查不到 / 查询失败 / 表不存在
#      一律 fail closed（拒绝），**绝不**把「我查不到注册表」变成「我允许访问」。
#      这与 src/authz/scope.py 的 material_scope_provisioned 原则完全一致：
#      "an unconfigured deployment is the most dangerous case to widen"。
#   3. synthetic 路径（CourseRAGService / 合成语料）本来就没有发布概念，
#      它**不消费**本闸门（构造时 resolver 默认 None），行为逐字节不变。
#      这不是「兜底放行」，而是「该路径不承担任务发布契约」——它没有真实库。
# --------------------------------------------------------------------------- #
QUESTION_SCOPE_COURSE_KNOWLEDGE = "course_knowledge"
QUESTION_SCOPE_LESSON_BOUND = "lesson_bound"

#: 课次绑定问答在真实库路径上被拒绝时的统一原因码（与工具层同源语义）。
REASON_TASK_NOT_PUBLISHED = "TASK_NOT_PUBLISHED"


def classify_question_scope(task_version_id: Any) -> str:
    """区分「普通课程知识问答」与「课次绑定问答」——D6 的唯一区分点。

    纯函数，无 I/O、无状态，因此可以单独单测（见
    tests/unit/test_rag_publish_gate.py::test_classify_question_scope_is_the_single_switch）。

    判定规则（fail closed 方向）：
      * None / 空串 / 纯空白 -> course_knowledge（调用方没有声明任何课次）
      * 其它任何非空字符串 -> lesson_bound（一旦声明课次，就必须被发布记录核实）
    注意：**未知取值不会**被当成 course_knowledge —— 只要带了 task_version_id
    就是课次绑定，资格判定必须走 published_tasks。这正是「未知取值 fail closed」
    在本区分点上的体现。
    """
    if task_version_id is None:
        return QUESTION_SCOPE_COURSE_KNOWLEDGE
    if not isinstance(task_version_id, str):
        # 非字符串的 task_version_id 属于契约错误方向：保守按课次绑定处理，
        # 让下游的发布资格判定拒绝它，而不是静默降级成普通问答。
        return QUESTION_SCOPE_LESSON_BOUND
    if not task_version_id.strip():
        return QUESTION_SCOPE_COURSE_KNOWLEDGE
    return QUESTION_SCOPE_LESSON_BOUND


class PublishedTaskRegistry:
    """真实任务发布记录（published_tasks）的只读查询器（**向后兼容门面**）。

    为什么独立成类：D6 的根因是「授权口径来自合成语料注册关系，而不是真实
    发布记录」。把发布记录的读取收敛到这一个只读类里，资格判定就只有一个
    数据源，可单测、可审计。

    ★ V2-D02 / L1：本类现在是一个**兼容门面**，真实实现搬到
      src/rag/publish_registry.py（可注入的只读注册表）。原因：D-01 之后
      发布事实写进**核心库**，而这里原先写死读**资产库** sqlite 路径，
      两个库没有同步机制 -> 教师新发布的任务在 RAG 侧永远查不到。

    两种用法（同一接口，互不干扰）
      * PublishedTaskRegistry(db_path)        -> 资产库 sqlite 实现（既有调用点，
        逐字节兼容：既有测试与合成环境完全不用改）
      * PublishedTaskRegistry(registry=impl)  -> 注入任意实现（生产注入核心库版）

    失败语义（fail closed，不可放宽，两个实现一致）
      * 数据源不可用 / 表不存在 / SQL 出错 -> 返回 None（"无法确定"）
      * 没有任何发布行 -> 返回空 frozenset（"确定未发布"）
      两者在下游**都导致拒绝**，绝不因为「查不到」就放行。
    """

    def __init__(self, db_path: Optional[str] = None, *,
                 registry: Optional[Any] = None) -> None:
        # 注入优先：装配层显式给了实现就用它（生产 = 核心库注册表）。
        if registry is not None:
            self._impl = registry
            self.db_path = getattr(registry, "db_path", None)
        else:
            from .publish_registry import AssetSqlitePublishRegistry
            self._impl = AssetSqlitePublishRegistry(db_path)
            self.db_path = db_path

    @property
    def impl(self) -> Any:
        """底层注册表实现（诊断面：registry_kind / status / reason）。"""
        return self._impl

    def describe(self) -> dict:
        """可安全输出的诊断信息（不含任何凭据）。"""
        fn = getattr(self._impl, "describe", None)
        if callable(fn):
            try:
                return fn()
            except Exception:  # noqa: BLE001 - 诊断失败不得影响放行判断
                pass
        return {"registry_kind": type(self._impl).__name__, "status": "unknown"}

    def published_classes(self, task_version_id: str) -> Optional[frozenset]:
        """返回该 task_version 已发布的班级集合；None = 无法确定（必须拒绝）。"""
        return self._impl.published_classes(task_version_id)


class CourseRAGService:
    """课程检索服务。ctx 由服务端注入，永不来自调用方输入。

    签名:
      __init__(index: LexicalIndex, ctx: TrustedContext,
               allowed_task_versions: Optional[Iterable[str]] = None,
               task_version_scope_map: Optional[Dict[str, Iterable[str]]] = None)
      search(query: str, task_version_id: str, top_k: int = 3) -> SearchResult
      verify_citations(citation_ids: List[str]) -> Dict[str, Any]
      answer_with_evidence(query: str, task_version_id: str) -> str
      derive_allowed_task_versions() -> frozenset

    allowed_task_versions: 可选的进一步收紧白名单。
    task_version_scope_map: 「任务版本 -> 所属班级」注册关系；None 时从索引片段
      推导。它与语料内容无关，是权限事实，故空语料也能通过授权闸门。
    """

    def __init__(
        self,
        index: LexicalIndex,
        ctx: TrustedContext,
        allowed_task_versions: Optional[Iterable[str]] = None,
        task_version_scope_map: Optional[Dict[str, Iterable[str]]] = None,
    ) -> None:
        if not isinstance(index, LexicalIndex):
            raise ContractError(FailCode.FAIL_SCHEMA, "index must be a LexicalIndex")
        # 服务端注入身份：只做校验，绝不从输入构造 TrustedContext。
        if not isinstance(ctx, TrustedContext):
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "ctx must be a server-injected TrustedContext, not caller-built",
            )
        self.index = index
        self.ctx = ctx
        self._explicit_versions: Optional[frozenset] = (
            frozenset(str(v) for v in allowed_task_versions)
            if allowed_task_versions is not None else None
        )
        self._scope_map: Optional[Dict[str, frozenset]] = (
            {
                str(tv): frozenset(str(cl) for cl in classes)
                for tv, classes in task_version_scope_map.items()
            }
            if task_version_scope_map is not None else None
        )

    # ------------------------------------------------------------------ #
    # 授权闸门（内部）
    # ------------------------------------------------------------------ #
    def _version_class_pairs(self) -> Dict[str, frozenset]:
        """权限事实：task_version_id -> 关联班级集合。"""
        if self._scope_map is not None:
            return dict(self._scope_map)
        mapping: Dict[str, set] = {}
        for c in self.index.all_chunks():
            mapping.setdefault(c.task_version_id, set()).add(c.class_id)
        return {tv: frozenset(cls) for tv, cls in mapping.items()}

    def derive_allowed_task_versions(self) -> frozenset:
        """由 ctx.class_scope_ids 推导的版本白名单（显式、可单测）。

        规则：
          1. 起点 = 注册关系中的全部版本（与 explicit_versions 求交，若有）；
          2. 仅保留「至少一个关联 class_id 满足 ctx.has_class(class_id)」的版本。
        ctx.class_scope_ids=[] 时结果必为空集 -> 显式 FAIL_AUTHZ（非静默 404）。
        注意：判定只看「注册关系 + ctx」，不看语料是否有片段，因此空语料仍可
        通过闸门并得到 NO_AUTHORIZED_EVIDENCE，而不是伪装成权限错误。
        """
        pairs = self._version_class_pairs()
        if self._explicit_versions is None:
            start = set(pairs.keys())
        else:
            start = set(self._explicit_versions) & set(pairs.keys())
        allowed = {
            tv for tv in start
            if any(self.ctx.has_class(cl) for cl in pairs.get(tv, frozenset()))
        }
        return frozenset(allowed)

    def _authorize(self, task_version_id: str) -> None:
        """显式权限闸门：不在白名单就抛 FAIL_AUTHZ（不退化成 404）。"""
        allowed = self.derive_allowed_task_versions()
        if task_version_id not in allowed:
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "task_version_id 不在 class_scope_ids 推导的白名单内: " + str(task_version_id),
                detail={
                    "task_version_id": task_version_id,
                    "class_scope_ids": list(self.ctx.class_scope_ids),
                    "derived_allowed": sorted(allowed),
                    "user_id": self.ctx.user_id,
                },
            )

    def _is_resolvable(self, chunk: Optional[CourseChunk], task_version_id: str) -> bool:
        """单条引用的回查判据：存在 + 已授权 + 版本匹配 + 班级在 scope 内。"""
        return bool(
            chunk is not None
            and chunk.authorized
            and chunk.task_version_id == task_version_id
            and self.ctx.has_class(chunk.class_id)
        )

    # ------------------------------------------------------------------ #
    # 公开 API
    # ------------------------------------------------------------------ #
    def search(self, query: str, task_version_id: str, top_k: int = 3) -> SearchResult:
        """检索：授权闸门 -> 索引(过滤先于排序) -> Citation -> 逐条回查。"""
        raw: Dict[str, Any] = {
            "query": query,
            "task_version_id": task_version_id,
            "top_k": top_k,
        }
        # 身份字段绝不允许出现在调用方输入里（冻结契约 P01-F11）。
        assert_no_identity_fields(raw)
        inp = strict_validate(RAGSearchInput, raw)

        # 1) 显式授权闸门（FAIL_AUTHZ，非静默 404）
        self._authorize(inp.task_version_id)

        # 2) 索引检索：只放行「本次请求的那一个版本」+ ctx 的班级范围；
        #    authorized_only=True。index 内部 FILTER BEFORE RANK 再兜一层。
        hits: List[Tuple[CourseChunk, float, str]] = self.index.search(
            inp.query,
            allowed_task_version_ids=[inp.task_version_id],
            allowed_class_ids=list(self.ctx.class_scope_ids),
            authorized_only=True,
            top_k=inp.top_k,
        )

        # 3) 逐条回查：只保留「.get 成功 + authorized + 版本/班级匹配」的引用。
        #    任何一条无法回查都不输出该引用（NEVER fabricate a citation）。
        citations: List[Citation] = []
        for chunk, score, reason in hits:
            got = self.index.get(chunk.chunk_id)
            if not self._is_resolvable(got, inp.task_version_id):
                continue
            citations.append(Citation(
                chunk_id=got.chunk_id,
                file_version=got.file_version,
                locator=got.locator,
                title=got.title,
                score=score,
                reason=reason,
            ))

        if not citations:
            return SearchResult(
                query=inp.query,
                task_version_id=inp.task_version_id,
                citations=[],
                resolved=False,
                reason=_NO_EVIDENCE_REASON,
            )
        if len(citations) != len(hits):
            # 部分回查失败：显式声明未解决，绝不把可疑引用混进已解决结果。
            return SearchResult(
                query=inp.query,
                task_version_id=inp.task_version_id,
                citations=citations,
                resolved=False,
                reason="PARTIAL_UNRESOLVED_CITATIONS",
            )
        return SearchResult(
            query=inp.query,
            task_version_id=inp.task_version_id,
            citations=citations,
            resolved=True,
            reason="RESOLVED: " + str(len(citations)) + " 条已授权引用均通过回查",
        )

    def verify_citations(self, citation_ids: List[str]) -> Dict[str, Any]:
        """Agent verify_citations 节点调用：逐个回查，识别伪造 / 越权 / 未授权来源。

        返回 {all_resolved: bool, per_id: {cid: status}, reason: str,
              checked: int, resolved_count: int}。
        空列表不视为「已解决」（避免把『没有引用』误判成通过）。
        """
        raw = {"citation_ids": citation_ids}
        assert_no_identity_fields(raw)
        inp = strict_validate(CitationVerificationInput, raw)
        allowed = self.derive_allowed_task_versions()

        per_id: Dict[str, str] = {}
        for cid in inp.citation_ids:
            chunk = self.index.get(cid)
            if chunk is None:
                per_id[cid] = "NOT_FOUND_FABRICATED"
            elif not chunk.authorized:
                per_id[cid] = "UNAUTHORIZED_DRAFT"
            elif chunk.task_version_id not in allowed or not self.ctx.has_class(chunk.class_id):
                per_id[cid] = "OUT_OF_SCOPE"
            else:
                per_id[cid] = _RESOLVED_STATUS

        resolved_count = sum(1 for s in per_id.values() if s == _RESOLVED_STATUS)
        if not inp.citation_ids:
            all_resolved = False
            reason = "NO_CITATIONS_TO_VERIFY: 无引用可核验，不视为已解决"
        else:
            all_resolved = resolved_count == len(inp.citation_ids)
            reason = (
                "ALL_RESOLVED" if all_resolved
                else "UNRESOLVED: 存在伪造/越权/未授权引用，禁止作为依据"
            )
        return {
            "all_resolved": all_resolved,
            "per_id": per_id,
            "reason": reason,
            "checked": len(inp.citation_ids),
            "resolved_count": resolved_count,
        }

    def answer_with_evidence(self, query: str, task_version_id: str) -> str:
        """生成简短中文答案：只引用已 resolved 的 chunk_id；未解决则明确拒答。

        纯函数：不写 trace、不写库、不改索引。FAIL_AUTHZ 同样落到「无依据」拒答，
        但 reason 保留显式权限信息（不是静默 404）。
        """
        try:
            result = self.search(query, task_version_id)
        except ContractError as exc:
            if exc.fail_code is FailCode.FAIL_AUTHZ:
                return _NO_BASIS_MESSAGE + "（FAIL_AUTHZ：请求版本不在授权范围内）"
            raise

        if not result.resolved:
            return _NO_BASIS_MESSAGE + "（" + result.reason + "）"

        ids = [c.chunk_id for c in result.citations]
        # 只输出本次 resolved 的 chunk_id，绝不拼入任何其它标识。
        return (
            "依据以下已授权课程片段（本地替代词法检索，仅引用本次回查通过的 chunk_id）："
            + "、".join(ids)
            + "。本回答不虚构来源。"
        )
