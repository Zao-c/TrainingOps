"""W3 Prompt 目录：三度真实 LLM Prompt 的唯一来源。

本包只管理——正文、版本、正文哈希、调用参数。
**不**做模型效果优化：那需要对照评测，不属于本轮。
"""
from .registry import PROMPT_REGISTRY, PromptSpec, describe, get, version_of

__all__ = ["PROMPT_REGISTRY", "PromptSpec", "get", "version_of", "describe"]
