"""真实教学资料资产库 / Real teaching-material asset library.

与 src/assets（100% 合成 SVG 的本地替代、只做合规门禁演示）不同，本包面对
**真实存在的教学文件**：PPT/Word/PDF/图片，位于五个经用户明确授权的一级目录。

授权边界（用户 2026-11-09 明确授权，见 docs/specs/asset-library-authorization.md）：
  * 允许：本地只读访问、盘点、分类、解析、图片提取、建立索引、资产库开发。
  * 禁止：修改/移动/删除/覆盖原始资料，禁止改动其中的 V1 仓库。
  * 外发：把原文/图片内容发送给外部 AI 模型前必须做敏感信息检查；无法确认
    安全的资料不得外发，需单独询问。

本包不伪造数据：没有真实文件就返回空结果并说明原因，绝不生成占位素材。
"""
from .authz import (
    AUTHORIZED_ROOTS, AuthorizationError, SourceAuthorization, AuthorizationRegistry,
    default_registry,
)
from .discovery import DiscoveredFile, DiscoverySummary, discover, classify

__all__ = [
    "AUTHORIZED_ROOTS", "AuthorizationError", "SourceAuthorization", "AuthorizationRegistry",
    "default_registry", "DiscoveredFile", "DiscoverySummary", "discover", "classify",
]
