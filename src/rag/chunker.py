"""课程 RAG / Course RAG —— 确定性文本切分（本地替代 / local substitute）。

业务问题：课程讲义需要先切成可检索片段，才能做逐条引用。切分必须「不丢字」：
学生看到的依据要能逐字回溯到原文，因此采用固定窗口 + overlap 的滑动切分，
并显式记录每个片段在原文中的起止偏移（locator 的 #secN）。

这里没有读取任何磁盘文件；docs 由 seed.py / 调用方以合成字符串传入。
未来若换成真实解析 + 向量化，split_document 的「不丢内容」契约仍需保持。
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Sequence

from .models import CourseChunk, DocumentSpec


def split_document(text: str, *, max_chars: int = 180, overlap: int = 40) -> List[str]:
    """把 text 切成重叠窗口，返回片段字符串列表（确定性、不丢字符）。

    规则（纯 stdlib，无 jieba）：
      - max_chars >= 1，overlap >= 0 且 overlap < max_chars，否则 ValueError；
      - 窗口步长 step = max_chars - overlap；
      - 窗口 [start, start+max_chars)，start 每次 += step，直到覆盖末尾；
      - 相邻窗口重叠 overlap 个字符；把这些重叠区去掉后按顺序拼接 == 原文；
      - 空字符串返回 []（不静默造出空片段）；
      - 末尾不足 max_chars 时保留真实尾部，不填充、不截断。

    CHARACTER PRESERVATION: 原文每个字符至少出现在一个片段中；把片段按
    overlap 去重拼接可无损还原原文（见 chunker_reassemble 与单测）。
    """
    if not isinstance(text, str):
        raise ValueError("text must be a str")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1:
        raise ValueError("max_chars must be a positive int")
    if not isinstance(overlap, int) or isinstance(overlap, bool) or overlap < 0:
        raise ValueError("overlap must be a non-negative int")
    if overlap >= max_chars:
        raise ValueError("overlap must be strictly smaller than max_chars")
    if not text:
        return []

    step = max_chars - overlap
    chunks: List[str] = []
    n = len(text)
    start = 0
    while start < n:
        end = min(start + max_chars, n)
        chunks.append(text[start:end])
        if end == n:
            break
        start += step
    return chunks


def chunker_reassemble(chunks: Sequence[str], overlap: int) -> str:
    """把 split_document 的结果按重叠区去重还原成原文，用于「不丢字」验收。

    第一个片段全保留，后续片段跳过前 overlap 个字符（与上一片段重复区）。
    """
    if not chunks:
        return ""
    if not isinstance(overlap, int) or overlap < 0:
        raise ValueError("overlap must be a non-negative int")
    parts: List[str] = [chunks[0]]
    for c in chunks[1:]:
        parts.append(c[overlap:] if len(c) > overlap else "")
    return "".join(parts)


def make_chunk_id(course_code: str, ordinal: int) -> str:
    """稳定 chunk_id：同 (course_code, ordinal) 两次运行必然相同。

    形如 CH-{course_code}-{ordinal:03d}-{8位内容无关摘要}；摘要仅由
    course_code 与 ordinal 决定，不含任何时间/随机量，因而可复现。
    """
    if not isinstance(course_code, str) or not course_code.strip():
        raise ValueError("course_code must be a non-empty str")
    if not isinstance(ordinal, int) or isinstance(ordinal, bool) or ordinal < 0:
        raise ValueError("ordinal must be a non-negative int")
    digest = hashlib.sha256((course_code + "|" + str(ordinal)).encode("utf-8")).hexdigest()[:8]
    return "CH-" + course_code + "-" + format(ordinal, "03d") + "-" + digest


def build_chunks_from_documents(docs: Sequence[Any]) -> List[CourseChunk]:
    """把合成文档（DocumentSpec 或等价 dict）切分为 CourseChunk 列表。

    locator 形如 {locator_prefix}#sec{ordinal}，ordinal 从 1 开始且稳定。
    每个片段继承文档的 authorized / tags / class_id / task_version_id。
    严格输入校验失败会规范化为 ContractError(FAIL_SCHEMA)。
    """
    from .models import strict_validate
    out: List[CourseChunk] = []
    for raw in docs:
        spec = raw if isinstance(raw, DocumentSpec) else strict_validate(
            DocumentSpec, dict(raw) if isinstance(raw, dict) else raw)
        pieces = split_document(spec.text, max_chars=spec.max_chars, overlap=spec.overlap)
        # 用 doc_id 做命名空间，避免多篇文档 course_code 相同导致 chunk_id 冲突；
        # make_chunk_id 本身仍按 (course_code, ordinal) 稳定，可独立调用与测试。
        id_namespace = spec.doc_id + "@" + spec.course_code
        for i, piece in enumerate(pieces, start=1):
            out.append(CourseChunk(
                chunk_id=make_chunk_id(id_namespace, i),
                task_version_id=spec.task_version_id,
                class_id=spec.class_id,
                course_code=spec.course_code,
                file_version=spec.file_version,
                locator=spec.locator_prefix + "#sec" + str(i),
                title=spec.title + " §" + str(i),
                text=piece,
                authorized=spec.authorized,
                tags=list(spec.tags),
            ))
    return out
