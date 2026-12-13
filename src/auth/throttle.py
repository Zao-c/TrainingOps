# -*- coding: utf-8 -*-
"""V2-D05 / Agent C / R-1：登录限流的来源归一化与摘要。

整改背景（docs/D-04-FINAL.md §10.1 R-1）
----------------------------------------
D-04 的限流主键只有 username：攻击者对任意合法账号连打 5 次错密码，
该账号就被锁 300 秒，正确密码也登不进来 —— 可被武器化的拒绝服务。

本模块的职责（只做两件事，判定逻辑在 service.py）
------------------------------------------------
1. normalize_source()：client_hint -> 稳定的来源桶。空值折叠为 "unknown"，
   使 D-04 单测（不传 client_hint）仍落在同一桶，既有断言逐字成立。
2. source_digest()：来源桶 -> 不可逆摘要，落库与日志都用它，绝不存明文 IP。

配置读取**委托** src/auth/config.py（Lead 维护的公共契约），本模块不复制
默认值/边界，避免两份配置分叉。auth_login_attempts 表结构与 migrations 不改。
"""
from __future__ import annotations

import hashlib
from typing import Any, Optional

from . import config as AUTH_CONFIG

#: 空来源统一折叠到这个桶。所有不传 client_hint 的调用（D-04 单测 / CLI）
#: 共享它，从而保持"同一来源连续失败"的既有语义。
UNKNOWN_SOURCE = "unknown"

#: 来源摘要长度（16 hex = 64 bit，足以区分来源且不可逆推 IP）。
SOURCE_DIGEST_CHARS = 16


def normalize_source(client_hint: Any) -> str:
    """client_hint -> 稳定的来源桶字符串。

    只做"去空白 + 小写 + 取代理链首跳 + 去端口 + 截断"，
    让同一物理来源产生同一个桶；空值折叠为 UNKNOWN_SOURCE。
    来源值由装配层从 HTTP 请求推导（见 http_session.py），绝不信任
    客户端自定义头里的任意字符串作为身份。
    """
    raw = str(client_hint or "").strip().lower()
    if not raw:
        return UNKNOWN_SOURCE
    first = raw.split(",", 1)[0].strip()
    if not first:
        return UNKNOWN_SOURCE
    if first.startswith("[") and "]" in first:
        first = first[1:first.index("]")]
    elif first.count(":") == 1:
        first = first.rsplit(":", 1)[0]
    return first[:128]


def source_digest(source: str) -> str:
    """来源桶 -> 不可逆摘要（落库/日志用它，绝不落明文 IP）。"""
    return hashlib.sha256(
        ("v2-d05-src|" + str(source or UNKNOWN_SOURCE)).encode("utf-8")
    ).hexdigest()[:SOURCE_DIGEST_CHARS]


def global_failed_threshold(environ=None) -> int:
    """账号级全局冷却阈值（委托 config）。"""
    return AUTH_CONFIG.global_failed_threshold(environ)


def global_cooldown_seconds(environ=None) -> int:
    """账号级全局冷却秒数（委托 config）。"""
    return AUTH_CONFIG.global_cooldown_seconds(environ)


def throttle_log_enabled(environ=None) -> bool:
    """是否记录来源摘要（委托 config）。"""
    return AUTH_CONFIG.throttle_log_sources(environ)


__all__ = [
    "UNKNOWN_SOURCE", "SOURCE_DIGEST_CHARS",
    "normalize_source", "source_digest", "global_failed_threshold",
    "global_cooldown_seconds", "throttle_log_enabled",
]
