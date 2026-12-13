# -*- coding: utf-8 -*-
"""V2-D04-A：会话 token 的生成与摘要。

承载方式
--------
不透明随机 token（`secrets.token_urlsafe(32)`，256 bit 熵），
服务端**只存 SHA-256 摘要**，明文 token 只在登录响应里出现一次。

为什么不用 JWT
-------------
* JWT 需要密钥分发/轮换，泄漏面更大；本项目没有独立的密钥管理设施。
* JWT 的无状态特性正是我们**不**想要的：本轮要求"可即时撤销"。
  不透明 token + 服务端摘要可以直接 UPDATE 一行把会话打死。

为什么 token 用 SHA-256 而不是 Argon2
------------------------------------
密码需要慢哈希，是因为密码熵低、可被字典/彩虹表攻击；token 是 256 bit
均匀随机的，字典攻击不成立。而登录后**每个请求**都要按 token 查会话，
慢哈希会把 O(1) 索引查找变成全表扫描 + N 次 KDF，直接不可用。
因此：token 用 SHA-256（可按 token_hash 建唯一索引），密码用 Argon2id。

关于时序比较
-----------
服务端不"比较" token，而是用摘要做等值索引查找，因此不存在逐字节比较
的时序泄漏面。若将来需要内存中比较，请用 `hmac.compare_digest`。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Optional

#: token 的随机字节数（32 字节 = 256 bit）。
TOKEN_BYTES = 32
#: 日志/审计里允许出现的前缀长度（摘要的前若干位，无法反推 token）。
FINGERPRINT_CHARS = 8


def new_token() -> str:
    """生成一个新的不透明会话 token（URL 安全、43 字符、256 bit 熵）。"""
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_digest(token: Optional[str]) -> str:
    """token -> 服务端存储用的 SHA-256 摘要（hex，64 字符）。

    空值返回空串（调用方据此判断"没有 token"，而不是抛异常）。
    这是**唯一**允许写入数据库的 token 表示形式。
    """
    if not token or not isinstance(token, str):
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_fingerprint(token: Optional[str]) -> str:
    """给日志用的 token 指印：摘要前 8 位。**绝不返回明文 token。**

    摘要前 8 位不足以反推 token，但足以在日志里把"同一次会话的多条记录"串起来。
    """
    digest = token_digest(token)
    return digest[:FINGERPRINT_CHARS] if digest else ""


def constant_time_equal(left: Optional[str], right: Optional[str]) -> bool:
    """常量时间字符串比较（需要比较共享秘密时使用）。"""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
