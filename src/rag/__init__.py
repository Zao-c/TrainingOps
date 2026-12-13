"""课程 RAG / Course RAG —— 独立限界上下文（模块 6，本地替代 / local substitute）。

业务问题：为 CourseProject -> Lesson -> PublishedLessonTask -> TrainingRun 主线上的
学生实训提问，提供「授权过滤、确定性词法检索、可回查引用、绝不虚构来源」的检索层。

★ LOCAL SUBSTITUTE ★ 纯内存 BM25 词法索引（非 embedding / 向量库），100% 合成
语料，无磁盘 I/O、无网络、无 trace 副作用；真实 embedding + 向量索引是未来替换项。

公开 API（见各子模块 docstring 与签名的详细说明）:
  models   - CourseChunk / Citation / SearchResult / RAGSearchInput /
             CitationVerificationInput / DocumentSpec / strict_validate
  chunker  - split_document / chunker_reassemble / make_chunk_id /
             build_chunks_from_documents
  index    - tokenize / LexicalIndex
  seed     - SYN_CORPUS / build_syn_index / SYN_* 常量
  service  - CourseRAGService
"""
from __future__ import annotations

from .models import (
    Citation,
    CitationVerificationInput,
    CourseChunk,
    DocumentSpec,
    RAGSearchInput,
    SearchResult,
    strict_validate,
)
from .chunker import (
    build_chunks_from_documents,
    chunker_reassemble,
    make_chunk_id,
    split_document,
)
from .index import LexicalIndex, tokenize
from .seed import (
    PRIMARY_ALLOWED_TASK_VERSIONS,
    SYN_C2_TASK_VERSION,
    SYN_COURSE_CODE,
    SYN_CORPUS,
    SYN_OTHER_CLASS_ID,
    SYN_OTHER_TASK_VERSION,
    SYN_PRIMARY_CLASS_ID,
    SYN_PRIMARY_TASK_VERSION,
    build_syn_index,
)
from .service import (QUESTION_SCOPE_COURSE_KNOWLEDGE, QUESTION_SCOPE_LESSON_BOUND,
                      PublishedTaskRegistry, classify_question_scope,
                      CourseRAGService)
# V2-D02 / L1：可注入的只读发布注册表（统一权威数据源）。
# 生产装配注入 CoreSessionPublishRegistry（核心库）；既有调用点
# PublishedTaskRegistry(db_path) 保持资产库 sqlite 兼容实现。
from .publish_registry import (AssetSqlitePublishRegistry,
                               BasePublishRegistry,
                               CoreSessionPublishRegistry,
                               UnavailablePublishRegistry,
                               build_publish_registry)
from .source import (DEFAULT_RAG_SOURCE, ENV_RAG_SOURCE, VALID_RAG_SOURCES,
                     build_rag_service, library_available, resolve_rag_source)
from .library_service import RealLibraryRAGService

__all__ = [
    "Citation", "CitationVerificationInput", "CourseChunk", "DocumentSpec",
    "RAGSearchInput", "SearchResult", "strict_validate",
    "build_chunks_from_documents", "chunker_reassemble", "make_chunk_id",
    "split_document",
    "LexicalIndex", "tokenize",
    "PRIMARY_ALLOWED_TASK_VERSIONS", "SYN_COURSE_CODE", "SYN_CORPUS",
    "SYN_C2_TASK_VERSION",
    "SYN_OTHER_CLASS_ID", "SYN_OTHER_TASK_VERSION", "SYN_PRIMARY_CLASS_ID",
    "SYN_PRIMARY_TASK_VERSION", "build_syn_index",
    "CourseRAGService",
    "QUESTION_SCOPE_COURSE_KNOWLEDGE", "QUESTION_SCOPE_LESSON_BOUND",
    "PublishedTaskRegistry", "classify_question_scope",
    "BasePublishRegistry", "CoreSessionPublishRegistry",
    "AssetSqlitePublishRegistry", "UnavailablePublishRegistry",
    "build_publish_registry",
    "RealLibraryRAGService",
    "DEFAULT_RAG_SOURCE", "ENV_RAG_SOURCE", "VALID_RAG_SOURCES",
    "resolve_rag_source", "build_rag_service", "library_available",
]
