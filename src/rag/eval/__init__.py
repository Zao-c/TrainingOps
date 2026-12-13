"""RAG 检索质量评测框架（Phase-02 / Teammate B）。

只读取真实库与评测集；不修改 src/library、src/authz、src/rag/library_service.py
等任何其它成员拥有的实现文件。检索链路与真实 Agent 主图同款：
RealLibraryRAGService.search() —— FTS5 match + SAFE/授权 SQL 过滤 + bm25 排序。
"""
from . import metrics
from .runner import (DEFAULT_DB, DEFAULT_GOLDEN, allowed_courses_for,
                     build_scope, build_service, load_dataset, run_evaluation)

__all__ = ["metrics", "load_dataset", "run_evaluation", "build_service",
           "build_scope", "allowed_courses_for", "DEFAULT_DB", "DEFAULT_GOLDEN"]
