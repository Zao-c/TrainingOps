# -*- coding: utf-8 -*-
"""V2-D04-A：密码哈希（Argon2id 优先，hashlib.scrypt 零依赖回退）。

接口契约（B 的 seed.py / cli.py 也依赖这三个函数）
------------------------------------------------
    hash_password(password)        -> str   带算法前缀的哈希串
    verify_password(stored, pw)    -> bool  恒定时间语义
    needs_rehash(stored)           -> bool  是否该在当前参数下重算

哈希串格式（前缀是迁移的抓手）
------------------------------
    $argon2id$v=19$m=...,t=...,p=...$<salt>$<hash>   Argon2id（argon2-cffi 原生）
    $scrypt$ln=...,r=...,p=...$<salt_b64>$<hash_b64> 零依赖回退

为什么带前缀：`needs_rehash()` 靠前缀判断算法与参数是否需要升级，
于是"从 scrypt 迁移到 argon2id"只需要在用户下次成功登录时顺手重算，
不需要一次性强制改密，也不需要停机。
调用方**只用这三个函数**，不要自己解析哈希串。

为什么 Argon2id 是首选
----------------------
OWASP 2024 密码存储首选 Argon2id：既抗 GPU/ASIC（内存硬），又抗侧信道
（混合模式）。参数选 OWASP 推荐的低档（19MiB / t=2 / p=1），
在本地 SQLite + 单进程演示环境下登录仍是毫秒级。

为什么还要 scrypt 回退
----------------------
argon2-cffi 是 C 扩展，换机器/换 Python 版本可能装不上。此时用标准库
hashlib.scrypt（同为内存硬 KDF，OWASP 也认可）在本进程内继续工作，
而不是"装不上就存明文/不可用"。回退是**运行时**自动选择，不是配置项：
装了 argon2 就永远用 argon2，不会因为环境变量写错而退回弱算法。

恒定时间比较
------------
* Argon2：argon2-cffi 的 verify() 内部按常量时间比较（PHC 库行为）。
* scrypt：我们自己用 hmac.compare_digest 比较字节串，绝不写 `==`。
* 另提供 verify_dummy_password()：用户不存在时跑一次真实的哈希校验，
  让"用户不存在"和"密码错误"两条路径的耗时同阶，避免用响应时间枚举用户名。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from typing import Optional

#: 算法前缀（唯一来源，needs_rehash 与测试都引用）。
ARGON2_PREFIX = "$argon2id$"
SCRYPT_PREFIX = "$scrypt$"

# ---------------------------------------------------------------------------
# Argon2id 参数（OWASP 2024 最低档）。改这里必须同时想清楚 needs_rehash。
# ---------------------------------------------------------------------------
ARGON2_TIME_COST = 2
ARGON2_MEMORY_COST_KIB = 19456   # 19 MiB
ARGON2_PARALLELISM = 1
ARGON2_HASH_LEN = 32
ARGON2_SALT_LEN = 16

# ---------------------------------------------------------------------------
# scrypt 参数（RFC 7914 / OWASP 推荐档）。n 必须是 2 的幂。
# ---------------------------------------------------------------------------
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_SALT_LEN = 16
SCRYPT_HASH_LEN = 32
#: maxmem 必须 >= 128 * n * r；这里留 2 倍余量。
SCRYPT_MAXMEM = 128 * SCRYPT_N * SCRYPT_R * 2

#: 密码最小长度（任务书 §7 要求"只做最小长度与基本约束"）。
MIN_PASSWORD_LENGTH = 8
#: 密码最大长度：Argon2 无实际限制，但拒绝超长输入可防 DoS。
MAX_PASSWORD_LENGTH = 1024

#: 本机是否装了 argon2-cffi（运行时探测一次，导入期决定，不读环境变量）。
try:  # pragma: no cover - 取决于环境
    from argon2 import PasswordHasher
    from argon2.exceptions import (
        InvalidHashError,
        VerificationError,
        VerifyMismatchError,
    )
    ARGON2_AVAILABLE = True
except ImportError:  # pragma: no cover
    PasswordHasher = None  # type: ignore[assignment]
    ARGON2_AVAILABLE = False

    class InvalidHashError(Exception):  # type: ignore[no-redef]
        """占位：未安装 argon2 时保持 except 子句可用。"""

    class VerificationError(Exception):  # type: ignore[no-redef]
        """占位：同上。"""

    class VerifyMismatchError(VerificationError):  # type: ignore[no-redef]
        """占位：同上。"""


def _hasher():
    """构造 Argon2 PasswordHasher（参数固定，便于 needs_rehash 判定）。"""
    return PasswordHasher(
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST_KIB,
        parallelism=ARGON2_PARALLELISM,
        hash_len=ARGON2_HASH_LEN,
        salt_len=ARGON2_SALT_LEN,
    )


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _check_password(password: Any) -> str:
    """密码入参校验。返回 str；非法输入抛 ValueError（调用方转 FAIL_SCHEMA）。"""
    if not isinstance(password, str):
        raise ValueError("password must be a string")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError("password must be at least %d characters" % MIN_PASSWORD_LENGTH)
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError("password must be at most %d characters" % MAX_PASSWORD_LENGTH)
    return password


# ---------------------------------------------------------------------------
# scrypt 回退
# ---------------------------------------------------------------------------
def _scrypt_hash(password: str) -> str:
    salt = secrets.token_bytes(SCRYPT_SALT_LEN)
    raw = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N,
                         r=SCRYPT_R, p=SCRYPT_P, maxmem=SCRYPT_MAXMEM,
                         dklen=SCRYPT_HASH_LEN)
    return "%sln=%d,r=%d,p=%d$%s$%s" % (
        SCRYPT_PREFIX, SCRYPT_N, SCRYPT_R, SCRYPT_P, _b64e(salt), _b64e(raw))


def _scrypt_verify(stored: str, password: str) -> bool:
    """按哈希串里**记录的参数**重算并恒定时间比较。"""
    try:
        head, salt_b64, hash_b64 = stored[len(SCRYPT_PREFIX):].split("$", 2)
        params = dict(part.split("=", 1) for part in head.split(","))
        n, r, p = int(params["ln"]), int(params["r"]), int(params["p"])
        salt, expected = _b64d(salt_b64), _b64d(hash_b64)
        maxmem = 128 * n * r * 2
        raw = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                             maxmem=maxmem, dklen=len(expected))
    except (ValueError, KeyError, TypeError):
        return False
    return hmac.compare_digest(raw, expected)


# ---------------------------------------------------------------------------
# 公共接口
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """生成带算法前缀的密码哈希串。装了 argon2 就用 Argon2id。"""
    pw = _check_password(password)
    if ARGON2_AVAILABLE:
        return _hasher().hash(pw)
    return _scrypt_hash(pw)


def verify_password(stored: Optional[str], password: Optional[str]) -> bool:
    """校验密码。任何异常形态都返回 False，绝不把畸形哈希变成"通过"。"""
    if not stored or not isinstance(stored, str) or not isinstance(password, str):
        return False
    if not password:
        return False
    try:
        if stored.startswith(ARGON2_PREFIX):
            if not ARGON2_AVAILABLE:
                # 装不上 argon2 时无法校验既有 argon2 哈希：明确失败，绝不降级放行。
                return False
            return bool(_hasher().verify(stored, password))
        if stored.startswith(SCRYPT_PREFIX):
            return _scrypt_verify(stored, password)
    except (VerificationError, InvalidHashError, ValueError, TypeError):
        return False
    # 未知算法前缀：失败关闭。
    return False


def needs_rehash(stored: Optional[str]) -> bool:
    """当前哈希是否应该被重算（算法或参数已落后）。

    * 未知/畸形/缺失 -> True（下次登录成功时顺手升级）。
    * scrypt 且 argon2 可用 -> True（可以升级到更强的算法）。
    * argon2 -> 交给 argon2 的 check_needs_rehash（参数变了才重算）。
    """
    if not stored or not isinstance(stored, str):
        return True
    if stored.startswith(ARGON2_PREFIX):
        if not ARGON2_AVAILABLE:  # pragma: no cover - 环境相关
            return False
        try:
            return bool(_hasher().check_needs_rehash(stored))
        except (InvalidHashError, ValueError, TypeError):
            return True
    if stored.startswith(SCRYPT_PREFIX):
        return True if ARGON2_AVAILABLE else _scrypt_params_outdated(stored)
    return True


def _scrypt_params_outdated(stored: str) -> bool:
    try:
        head = stored[len(SCRYPT_PREFIX):].split("$", 1)[0]
        params = dict(part.split("=", 1) for part in head.split(","))
        return (int(params["ln"]) < SCRYPT_N
                or int(params["r"]) < SCRYPT_R
                or int(params["p"]) < SCRYPT_P)
    except (ValueError, KeyError, TypeError):
        return True


# ---------------------------------------------------------------------------
# 时序攻击对策：用户不存在时也跑一次真实哈希校验
# ---------------------------------------------------------------------------
#: 一个固定的合成密码 + 其哈希，进程内只算一次。
#: 目的是让"账号不存在"分支付出与"密码错误"分支同阶的 CPU 时间。
_DUMMY_PASSWORD = "synthetic-dummy-password-not-a-real-secret"
_DUMMY_HASH: Optional[str] = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(_DUMMY_PASSWORD)
    return _DUMMY_HASH


def verify_dummy_password(password: Optional[str]) -> bool:
    """跑一次无意义的哈希校验，只为消耗与真实校验相当的时间。

    恒返回 False —— 调用方**必须**把它当作"验证失败"，不要用返回值做判断。
    """
    verify_password(_dummy_hash(), password if isinstance(password, str) else "")
    return False


def describe() -> dict:
    """算法自描述（给 /api/health 与报告用；不含任何秘密）。"""
    return {
        "argon2_available": ARGON2_AVAILABLE,
        "active_algorithm": ARGON2_PREFIX.strip("$") if ARGON2_AVAILABLE else "scrypt",
        "argon2_params": ({"time_cost": ARGON2_TIME_COST,
                           "memory_cost_kib": ARGON2_MEMORY_COST_KIB,
                           "parallelism": ARGON2_PARALLELISM}
                          if ARGON2_AVAILABLE else None),
        "scrypt_params": {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P},
        "min_password_length": MIN_PASSWORD_LENGTH,
    }


__all__ = [
    "ARGON2_AVAILABLE", "ARGON2_PREFIX", "SCRYPT_PREFIX",
    "MIN_PASSWORD_LENGTH", "hash_password", "verify_password", "needs_rehash",
    "verify_dummy_password", "describe",
]

#: 避免 `os` 未使用告警（保留以便未来读环境变量做参数覆盖）。
_ = os
