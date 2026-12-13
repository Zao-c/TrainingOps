"""Whitelisted, desensitised structured trace (local JSONL substitute).

docs/specs/contract-dictionary.md §6. No plaintext conversation, credentials,
raw sensitive images or document bodies are ever allowed in a trace row.
"""
from __future__ import annotations
import json
import os
import threading
from typing import Any, Dict, FrozenSet, Optional
from pydantic import BaseModel, ConfigDict, Field

TRACE_WHITELIST: FrozenSet[str] = frozenset({
    "trace_id", "request_id", "user_hash", "tenant_id", "class_scope_ids",
    "training_run_id", "thread_id", "node_name", "model_id", "prompt_version",
    "tool_name", "validation_result", "evidence_ids", "response_status",
    "duration_ms", "operation_id", "record_id", "error_category",
})

FORBIDDEN_TRACE_KEYS: FrozenSet[str] = frozenset({
    "user_id", "password", "secret", "token", "api_key", "credential",
    "conversation", "messages", "raw_text", "document_body", "image_base64",
})


class TraceEvent(BaseModel):
    """extra=forbid guarantees the whitelist is enforced at the type level."""
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(min_length=1)
    request_id: str = ""
    node_name: str = ""
    tool_name: str = ""
    response_status: str = ""
    error_category: str = ""
    user_hash: str = ""
    tenant_id: str = ""
    class_scope_ids: list = Field(default_factory=list)
    training_run_id: str = ""
    thread_id: str = ""
    model_id: str = ""
    prompt_version: str = ""
    validation_result: str = ""
    evidence_ids: list = Field(default_factory=list)
    duration_ms: int = 0
    operation_id: str = ""
    record_id: str = ""

    @classmethod
    def from_fields(cls, trace_id: str, **fields: Any) -> "TraceEvent":
        leaked = sorted(set(fields) & FORBIDDEN_TRACE_KEYS)
        if leaked:
            raise ValueError("forbidden trace fields: " + ", ".join(leaked))
        unknown = sorted(set(fields) - TRACE_WHITELIST)
        if unknown:
            raise ValueError("non-whitelisted trace fields: " + ", ".join(unknown))
        return cls(trace_id=trace_id, **fields)


class JsonlTraceSink:
    """Append-only local JSONL sink. Thread-safe, no external service."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)

    def emit(self, event: TraceEvent) -> None:
        row = event.model_dump(exclude_none=False)
        line = json.dumps(row, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + chr(10))


# ---------------------------------------------------------------------------
# TO-03 / PERF-03：从文件尾**倒序分块**读取最近 N 行（而不是整文件读入再切片）
#
# 为什么不能再用 readlines()[-limit:]
#   追踪 JSONL 是只追加的日志，读的人永远只关心「最近发生了什么」。旧实现把
#   5 万行（约 11.2 MB）整份读进内存再切末 10 行，峰值内存随日志长度**线性
#   增长**，而实际需要的只是文件尾部几百字节。日志越长越慢越吃内存 ——
#   恰恰在最需要看日志的排障场景下最糟。
#
# 这里的实现把开销压到「只和 limit 有关」：
#   * 以二进制模式打开，seek 到文件尾，按 chunk_size 向前倒序读块；
#   * 每块按行切分后从后往前取行，凑够 limit 条**有效**行即停；
#   * 累计读取量达到 max_bytes 也停 —— 这是内存的硬上界，日志文件再大
#     也不会被整份读入。
#
# 安全边界（一律返回空列表而不是抛错，读日志绝不能把页面打成 500）：
#   * 文件不存在 / 不可读 -> []
#   * 空文件 -> []
#   * 末行没有换行符（正在被写入）或末行是损坏的 JSON -> 跳过该行继续往前取
#   * 二进制里出现无法按 UTF-8 解码的字节 -> 跳过该行
#
# 为什么 limit 有上界：调用方是 HTTP 查询参数，limit 直接决定读取量。
# 钳在 [1, 100] 与既有 recent_trace 的语义保持一致，避免一个 limit=10**9
# 的请求把整份日志读回来，重新引入本函数要消灭的问题。
# ---------------------------------------------------------------------------
TAIL_CHUNK_SIZE = 8192
TAIL_MAX_BYTES = 1024 * 1024
TAIL_LIMIT_MAX = 100


#: 无效行（空行 / 截断 / 损坏 JSON / 非 UTF-8）的哨兵值。
#: 为什么用哨兵而不是 None：合法 JSON 的 `null` 也是一个有效值，用它当
#: 「解析失败」会把 null 行误判成损坏行，与旧实现 readlines() 的语义不一致。
_INVALID_LINE = object()


def _decode_tail_line(raw: bytes):
    """一行原始字节 -> 解析后的 JSON 值；无效行返回 _INVALID_LINE。

    与旧实现「readlines() 后逐行 json.loads，失败的 continue」等价：
    任何**能**解析的 JSON 值都原样返回（含 null / 数字 / 数组），
    只有空行、截断行、损坏 JSON 与非 UTF-8 字节才被丢弃。
    """
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return _INVALID_LINE
    if not text:
        return _INVALID_LINE
    try:
        return json.loads(text)
    except ValueError:
        return _INVALID_LINE


def read_tail_lines(path: str, limit: int = 10, chunk_size: int = TAIL_CHUNK_SIZE,
                    max_bytes: int = TAIL_MAX_BYTES) -> list:
    """倒序分块读取 JSONL 的末 limit 条**有效**行，按文件原顺序返回。

    返回值语义与旧实现 readlines()[-limit:] 后逐行 json.loads 一致：仍是
    「文件里最后 limit 条能解析成 JSON 对象的行」，顺序仍是从旧到新。
    差别只在读取方式：峰值内存由 max_bytes 封顶，不再随文件大小增长。
    """
    want = max(1, min(int(limit), TAIL_LIMIT_MAX))
    if chunk_size < 1 or max_bytes < 1:
        return []
    try:
        fh = open(path, "rb")
    except OSError:
        return []
    rows = []
    carry = b""          # 与上一块相接的未完整行（属于更早的内容）
    consumed = 0
    try:
        fh.seek(0, os.SEEK_END)
        position = fh.tell()
        while position > 0 and len(rows) < want and consumed < max_bytes:
            step = min(chunk_size, position, max_bytes - consumed)
            if step <= 0:
                break
            position -= step
            fh.seek(position)
            consumed += step
            buffer = fh.read(step) + carry
            if position > 0:
                # 块首那一段与更早的内容相接，留到下一轮拼接
                parts = buffer.split(b"\n")
                carry = parts[0]
                candidates = parts[1:]
            else:
                carry = b""
                candidates = buffer.split(b"\n")
            for raw in reversed(candidates):
                row = _decode_tail_line(raw)
                if row is _INVALID_LINE:
                    continue
                rows.append(row)
                if len(rows) >= want:
                    break
    except OSError:
        return []
    finally:
        fh.close()
    rows.reverse()
    return rows
