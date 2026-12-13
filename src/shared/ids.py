"""统一 ID 生成：两种长度契约，用不同函数名表达差异。

为什么不是"一个 new_id(prefix)"
--------------------------------
本仓库的 ID 有两种**互不兼容的长度契约**：

| 契约 | 形状 | 使用者 |
|---|---|---|
| 12 位十六进制 | <prefix>-<12 hex> | 业务实体（OP/PR/DR/AR/BK/TK/GR/CL ...） |
| 16 位十六进制 | <prefix>-<16 hex> | 认证域（SES/ATT/AUD/OPCLI） |

12 位 = 48 bit 随机；16 位 = 64 bit。认证域用更长的不可猜测 ID 是**安全语义**，
不是随手写的差异。如果把它们合并成一个函数，要么让业务 ID 变长（破坏既有
主键与测试断言），要么让会话 ID 变短（降低不可猜测性）——两种都不可接受。

因此本模块提供两个具名函数，前缀由调用方给出（前缀本身是业务语义的一部分）。

还有一类 ID **不是随机的**：由内容派生的确定性 ID（如 doc_id_for(sha256)），
它们属于内容寻址，不在本模块范围内——随机 ID 工具不应被用来伪造确定性。
"""
from __future__ import annotations

import uuid

#: 业务实体的十六进制长度（48 bit）。
BUSINESS_ID_HEX_LEN = 12

#: 认证/会话实体的十六进制长度（64 bit，刻意更长以降低可猜测性）。
AUTH_ID_HEX_LEN = 16


def new_business_id(prefix: str) -> str:
    """业务实体 ID：prefix + 12 位十六进制。

    等价于迁移前各处 prefix + uuid.uuid4().hex[:12]，逐字节同构。
    prefix 由调用方决定（OP-/PR-/DR-/AR-/BK-/TK- ...），因为它承载业务语义。
    """
    return str(prefix) + uuid.uuid4().hex[:BUSINESS_ID_HEX_LEN]


def new_auth_id(prefix: str) -> str:
    """认证域 ID：prefix + 16 位十六进制。

    等价于迁移前 prefix + uuid.uuid4().hex[:16]（SES-/ATT-/AUD-/OPCLI-）。
    **不要**用它生成业务 ID，反之亦然。
    """
    return str(prefix) + uuid.uuid4().hex[:AUTH_ID_HEX_LEN]


__all__ = [
    "new_business_id", "new_auth_id", "BUSINESS_ID_HEX_LEN", "AUTH_ID_HEX_LEN",
]
