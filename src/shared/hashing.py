"""统一用户哈希：脱敏身份的唯一实现。

契约（不得随意更改）
--------------------
    user_hash(user_id) = sha256(str(user_id or "").encode("utf-8")).hexdigest()[:12]

- **输入**：user_id（明文），允许 None / 非 str（统一 str() 转换）
- **编码**：UTF-8
- **盐**：**无盐**。这是刻意的：历史 Trace、审计记录、教师视图全部用同一口径，
  加盐会让所有历史记录无法比对
- **域隔离**：**不做**域隔离（同上，跨表比对需要同一口径）
- **算法**：SHA-256
- **输出**：小写十六进制前 12 位（48 bit 截断）

兼容约束
--------
数据库列 actor_hash / reviewer_hash 为 String(32)，实际存 12 字符；
历史行的值必须与新计算结果**逐字节相同**，否则教师按 hash 反查学生会失效
（/api/teacher/dashboard/students/{user_hash}）。

为什么从"无空值保护"改成"空值安全"
-----------------------------------
迁移前 TrustedContext.user_hash() 直接 .encode()，另两处用 str(x or "")。
统一到空值安全版本对**正常输入**（非空 str）结果完全相同——而正常输入是
唯一可达的路径：所有 user_id 列都是 nullable=False，请求体身份字段
又被 P01-F11 整体拒绝。因此这是健壮性提升，不是行为变更。
"""
from __future__ import annotations

from hashlib import sha256

#: 输出截断长度（字符数，也是十六进制位数）。
USER_HASH_LEN = 12

#: 数据库列容量（contracts 与 models 里 String(32)），保留以说明余量。
USER_HASH_COLUMN_LEN = 32


def user_hash(user_id: object) -> str:
    """脱敏用户标识：sha256(utf-8) 前 12 位十六进制。

    对 None / 空串返回空串的哈希（合法值），绝不抛异常。
    """
    return sha256(str(user_id or "").encode("utf-8")).hexdigest()[:USER_HASH_LEN]


__all__ = ["user_hash", "USER_HASH_LEN", "USER_HASH_COLUMN_LEN"]
