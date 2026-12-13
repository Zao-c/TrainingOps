"""课程 RAG / Course RAG —— Pydantic v2 数据契约（本地替代 / local substitute）。

业务问题：V2 的产品主线是 CourseProject -> Lesson -> PublishedLessonTask ->
TrainingRun。学生在实训任务中提问时，Agent 必须给出「可回溯、不虚构」的课程
依据：每条检索命中都要携带 chunk_id / file_version / locator，供 Agent 的
verify_citations 节点逐个回查，禁止凭空捏造来源。

本模块只定义纯内存数据结构与输入校验；检索实现在 index.py（确定性词法
BM25），不是 embedding + 向量库，也不读磁盘、不访问网络。语料 100% 为代码内
合成字符串。未来替换为真实向量检索时，本文件的字段契约保持不变。
"""
from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


def _require_non_empty(value: Any, field_name: str) -> str:
    """统一非空字符串校验，返回原字符串（不做 trim，保持可回溯性）。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(field_name + " must be a non-empty string")
    return value


class CourseChunk(BaseModel):
    """一个可检索的课程文本片段（100% 合成，本地替代）。

    chunk_id 稳定不变；locator 形如 synthetic/lesson_step2.md#sec2；
    authorized=False 表示未审核草稿，任何授权检索都不得返回。
    """
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    task_version_id: str
    class_id: str
    course_code: str
    file_version: str
    locator: str
    title: str
    text: str
    authorized: bool
    tags: List[str] = Field(default_factory=list)

    @field_validator("chunk_id", "task_version_id", "class_id", "course_code",
                     "file_version", "locator", "title")
    @classmethod
    def _non_empty(cls, v: str, info: Any) -> str:
        return _require_non_empty(v, info.field_name)


class Citation(BaseModel):
    """回答里的一条引用。reason 解释「为什么命中」，便于核验无虚构来源。"""
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    file_version: str
    locator: str
    title: str
    score: float
    reason: str

    @field_validator("chunk_id", "file_version", "locator", "title", "reason")
    @classmethod
    def _non_empty(cls, v: str, info: Any) -> str:
        return _require_non_empty(v, info.field_name)


class SearchResult(BaseModel):
    """一次检索的完整结果。resolved=False 时 citations 必须为空（绝不降级伪造）。"""
    model_config = ConfigDict(extra="forbid")

    query: str
    task_version_id: str
    citations: List[Citation] = Field(default_factory=list)
    resolved: bool
    reason: str

    @field_validator("query", "task_version_id", "reason")
    @classmethod
    def _non_empty(cls, v: str, info: Any) -> str:
        return _require_non_empty(v, info.field_name)


class RAGSearchInput(BaseModel):
    """CourseRAGService.search 的严格输入（服务端注入的 ctx 不在这里）。"""
    model_config = ConfigDict(extra="forbid")

    query: str
    task_version_id: str
    top_k: int = Field(default=3, ge=1, le=20)

    @field_validator("query", "task_version_id")
    @classmethod
    def _non_empty(cls, v: str, info: Any) -> str:
        return _require_non_empty(v, info.field_name)


class CitationVerificationInput(BaseModel):
    """verify_citations 的严格输入；供 Agent verify_citations 节点调用。"""
    model_config = ConfigDict(extra="forbid")

    citation_ids: List[str] = Field(default_factory=list)

    @field_validator("citation_ids")
    @classmethod
    def _each_non_empty(cls, v: List[str]) -> List[str]:
        out: List[str] = []
        for item in v:
            out.append(_require_non_empty(item, "citation_ids[]"))
        return out


class DocumentSpec(BaseModel):
    """build_chunks_from_documents 的严格输入：一篇合成课程文档。"""
    model_config = ConfigDict(extra="forbid")

    doc_id: str
    course_code: str
    task_version_id: str
    class_id: str
    file_version: str
    locator_prefix: str
    title: str
    text: str
    authorized: bool = True
    tags: List[str] = Field(default_factory=list)
    max_chars: int = Field(default=180, ge=1)
    overlap: int = Field(default=40, ge=0)

    @field_validator("doc_id", "course_code", "task_version_id", "class_id",
                     "file_version", "locator_prefix", "title")
    @classmethod
    def _non_empty(cls, v: str, info: Any) -> str:
        return _require_non_empty(v, info.field_name)

    @field_validator("overlap")
    @classmethod
    def _overlap_lt_max(cls, v: int, info: Any) -> int:
        data = info.data or {}
        max_chars = data.get("max_chars")
        if isinstance(max_chars, int) and v >= max_chars:
            raise ValueError("overlap must be strictly smaller than max_chars")
        return v


def strict_validate(model: Any, payload: Dict[str, Any]) -> BaseModel:
    """把 Pydantic 校验失败统一规范化为 ContractError(FAIL_SCHEMA)。

    注意：这里不能 import src.contracts 之外的业务包；ContractError 来自冻结契约层。
    """
    from src.contracts import ContractError, FailCode  # 局部导入，避免包初始化期循环
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "严格输入校验失败: " + model.__name__,
            detail={"errors": [
                {"loc": [str(x) for x in e.get("loc", [])], "type": str(e.get("type", ""))}
                for e in exc.errors()
            ]},
        ) from None
