"""课程 RAG / Course RAG —— 确定性词法/BM25 本地索引（本地替代 / local substitute）。

业务问题：学生提问需要可回溯的课程依据。本索引用纯 stdlib 实现的
「中文字符二元组 bigram + ASCII 单词」分词与 BM25 打分，提供可复现、可单测的
检索行为；它 **不是** embedding 模型、不是向量数据库、不访问网络、不读磁盘。

★ 本地替代声明 / LOCAL SUBSTITUTE ★
  真实系统应使用 embedding + 向量索引（如 pgvector / FAISS）+ 重排模型；
  这里用 BM25 词法打分替代，仅为了让「过滤 -> 排序 -> 引用回查」链路
  在 SQLite/纯内存环境下可运行、可复现、可断言。本文件不产生任何 trace 副作用。

关键不变量：FILTER BEFORE RANK。跨班级 / 错版本 / 未授权(authorized=False)
的片段在打分之前就被排除，即使它的关键词命中数全场最高也绝不进入结果。
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .models import CourseChunk

# BM25 超参数（固定常量，保证两次调用打分完全一致）
_K1 = 1.5
_B = 0.75
_SCORE_DIGITS = 6


def _is_cjk(ch: str) -> bool:
    """CJK 统一表意文字基本区；足够覆盖合成教学语料。"""
    return "\u4e00" <= ch <= "\u9fff"


def tokenize(text: str) -> List[str]:
    """自定义分词：中文连续串切成相邻二元组(bigram)，ASCII 连续字母数字成词。

    - 中文单字段（长度为 1）保留单字，避免丢内容；
    - ASCII 单词统一小写；标点 / 空白 / 全角符号跳过；
    - 纯 stdlib，无 jieba、无第三方分词器；
    - 确定性：同一输入永远得到同一 token 列表。
    """
    if not isinstance(text, str):
        raise ValueError("text must be a str")
    tokens: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isascii() and ch.isalnum():
            j = i
            while j < n and text[j].isascii() and text[j].isalnum():
                j += 1
            tokens.append(text[i:j].lower())
            i = j
        elif _is_cjk(ch):
            j = i
            while j < n and _is_cjk(text[j]):
                j += 1
            run = text[i:j]
            if len(run) == 1:
                tokens.append(run)
            else:
                for k in range(len(run) - 1):
                    tokens.append(run[k:k + 2])
            i = j
        else:
            i += 1
    return tokens


class LexicalIndex:
    """内存 BM25 词法索引（本地替代）。API: add / get / all_chunks / search。

    search 返回 [(CourseChunk, score, reason)]，排序键显式为 (-score, chunk_id)，
    因此结果稳定可复现；top_k 只截断排序后的候选，不会绕过过滤。
    """

    def __init__(self) -> None:
        self._chunks: Dict[str, CourseChunk] = {}
        self._tokens: Dict[str, List[str]] = {}

    def add(self, chunk: CourseChunk) -> CourseChunk:
        """登记一个片段；重复且内容相同的 chunk_id 幂等，内容冲突则报错。"""
        if not isinstance(chunk, CourseChunk):
            raise TypeError("add() requires a CourseChunk")
        prev = self._chunks.get(chunk.chunk_id)
        if prev is not None:
            if prev.model_dump() == chunk.model_dump():
                return prev
            raise ValueError("duplicate chunk_id with different content: " + chunk.chunk_id)
        self._chunks[chunk.chunk_id] = chunk
        # title / tags 一并入索引，便于按课程主题词命中；text 为主体。
        blob = chunk.text + " " + chunk.title + " " + " ".join(chunk.tags)
        self._tokens[chunk.chunk_id] = tokenize(blob)
        return chunk

    def get(self, chunk_id: str) -> Optional[CourseChunk]:
        """精确回查：供 verify_citations 判定「引用是否真实存在」。"""
        return self._chunks.get(str(chunk_id))

    def all_chunks(self) -> List[CourseChunk]:
        """按 chunk_id 排序返回全部片段（确定性遍历，供 service 推导授权范围）。"""
        return [self._chunks[k] for k in sorted(self._chunks)]

    def __len__(self) -> int:
        return len(self._chunks)

    def search(
        self,
        query: str,
        *,
        allowed_task_version_ids: Iterable[str],
        allowed_class_ids: Iterable[str],
        authorized_only: bool = True,
        top_k: int = 3,
    ) -> List[Tuple[CourseChunk, float, str]]:
        """过滤后再排序的 BM25 检索。

        参数:
          allowed_task_version_ids / allowed_class_ids: 服务端注入的授权范围；
          authorized_only=True 时 authorized=False 的草稿绝不返回。
        返回: [(CourseChunk, score, reason)]，score 已 round 到 6 位；
              排序键 (-score, chunk_id)；无命中或无候选时返回 []。
        """
        if not isinstance(query, str):
            raise ValueError("query must be a str")
        if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
            raise ValueError("top_k must be a positive int")
        tv_allow = frozenset(str(x) for x in allowed_task_version_ids)
        cl_allow = frozenset(str(x) for x in allowed_class_ids)

        # ---- STEP 1: FILTER BEFORE RANK（硬性不变量）----
        # 只有同时满足「版本 + 班级 + 授权」的片段才成为候选。
        # 跨班 / 错版本 / 未授权片段在此被丢弃，后面完全看不到它们。
        candidates: List[CourseChunk] = [
            c for c in self.all_chunks()
            if c.task_version_id in tv_allow
            and c.class_id in cl_allow
            and (c.authorized or not authorized_only)
        ]
        if not candidates:
            return []

        q_tokens = tokenize(query)
        if not q_tokens:
            return []
        q_counts = Counter(q_tokens)

        # ---- STEP 2: 仅在候选集上统计 df / avgdl（过滤后的语料统计量）----
        # 注意：idf 只由候选集计算，被过滤掉的片段不参与任何统计量，
        # 从而「即使它是全场最佳关键词匹配也绝不返回」得到结构性保证。
        token_lists: Dict[str, List[str]] = {
            c.chunk_id: self._tokens[c.chunk_id] for c in candidates
        }
        df: Counter = Counter()
        total_len = 0
        for cid, toks in token_lists.items():
            df.update(set(toks))
            total_len += len(toks)
        n_docs = len(candidates)
        avgdl = (total_len / n_docs) if n_docs else 0.0
        idf: Dict[str, float] = {}
        for t, d in df.items():
            idf[t] = math.log(1.0 + (n_docs - d + 0.5) / (d + 0.5))

        # ---- STEP 3: 打分 + 确定性排序 ----
        scored: List[Tuple[CourseChunk, float, str]] = []
        for c in candidates:
            toks = token_lists[c.chunk_id]
            tf = Counter(toks)
            dl = len(toks)
            denom_base = _K1 * (1.0 - _B + _B * (dl / avgdl if avgdl else 0.0))
            score = 0.0
            matched: List[str] = []
            for t, qtf in q_counts.items():
                f = tf.get(t, 0)
                if f == 0:
                    continue
                contrib = idf.get(t, 0.0) * (f * (_K1 + 1.0)) / (f + denom_base) * qtf
                score += contrib
                matched.append(t)
            if score <= 0.0:
                continue
            score = round(score, _SCORE_DIGITS)
            reason = (
                "BM25本地替代: 命中词=[{m}] 命中数={n} "
                "过滤后范围(task_version={tv}, class={cl}, authorized_only={ao})"
            ).format(
                m=",".join(sorted(set(matched))),
                n=len(set(matched)),
                tv=c.task_version_id,
                cl=c.class_id,
                ao=authorized_only,
            )
            scored.append((c, score, reason))

        # 显式排序键：-score 优先，chunk_id 兜底打破平局（保证完全确定性）
        scored.sort(key=lambda row: (-row[1], row[0].chunk_id))
        return scored[:top_k]
