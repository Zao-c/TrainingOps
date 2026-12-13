# -*- coding: utf-8 -*-
"""V2-D04-AUTH-RBAC：认证配置解析 + 启动期安全闸门。

维护：Lead（公共契约，A/B 都依赖它，避免两边各自发明模式字符串）。

设计铁律
--------
1. **默认 real（默认拒绝）**。不设 `V2_AUTH_MODE` 时一律按真实认证运行，
   绝不允许"忘了配就退化成演示身份"。
2. **demo 必须显式开启，且生产环境启动即失败**。`V2_ENV=production` 与
   `V2_AUTH_MODE=demo` 同时出现时抛 `AuthConfigError`。这是**进程级**错误
   （RuntimeError 子类，不是 ContractError），装配层在构造期让它冒泡，
   进程直接起不来。
3. **未知取值失败关闭**。`V2_AUTH_MODE=reall` 这种拼写错误抛错，而不是
   悄悄回落到 real 或 demo。
4. 本模块只读传入的 environ（默认 `os.environ`）；**绝不读取任何
   .env / 密钥文件正文**。

为什么 environ 可注入
--------------------
测试必须能在不污染进程环境变量的前提下覆盖「开发 / 生产 × real / demo」
全部组合，因此每个函数都接受可选的 `environ`。

本文件由 Lead 建立；会话参数（TTL / 限流）由 Agent A 在本轮补充，
供 AuthService 使用，命名保持与本模块前缀一致。
"""
from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Optional

#: 认证模式取值（冻结；新增模式需同时改 resolve_auth_mode 与文档）。
AUTH_MODE_REAL = "real"
AUTH_MODE_DEMO = "demo"
AUTH_MODES = (AUTH_MODE_REAL, AUTH_MODE_DEMO)
#: 默认模式：real。默认拒绝是安全默认值，不是为了方便。
DEFAULT_AUTH_MODE = AUTH_MODE_REAL

#: 视为"生产环境"的 V2_ENV 取值。
PRODUCTION_VALUES = ("production", "prod", "live")

#: 环境变量名（唯一来源，测试与文档都引用这些常量）。
ENV_AUTH_MODE = "V2_AUTH_MODE"
ENV_DEPLOYMENT = "V2_ENV"
ENV_SESSION_TTL = "V2_AUTH_SESSION_TTL_SECONDS"
ENV_MAX_FAILED_ATTEMPTS = "V2_AUTH_MAX_FAILED_ATTEMPTS"
ENV_LOCK_WINDOW = "V2_AUTH_LOCK_WINDOW_SECONDS"

# V2-D05 / R-1（Agent C 追加）：多维限流的新配置项。
# **不改**上面任何 DEFAULT_* 的默认值（D-04 单测依赖 5 次/300 秒），
# 也不改 resolve_auth_mode() 的语义。新增项全部有独立默认值与上下限。
ENV_GLOBAL_FAILED_THRESHOLD = "V2_AUTH_GLOBAL_FAILED_THRESHOLD"
ENV_GLOBAL_COOLDOWN_SECONDS = "V2_AUTH_GLOBAL_COOLDOWN_SECONDS"
ENV_THROTTLE_LOG_SOURCES = "V2_AUTH_THROTTLE_LOG_SOURCES"

#: 会话 TTL：默认 8 小时；下限 1 分钟、上限 30 天。
DEFAULT_SESSION_TTL_SECONDS = 8 * 3600
MIN_SESSION_TTL_SECONDS = 60
MAX_SESSION_TTL_SECONDS = 30 * 24 * 3600

#: 登录失败限流：连续失败 5 次后锁定 300 秒。
DEFAULT_MAX_FAILED_ATTEMPTS = 5
MIN_FAILED_ATTEMPTS = 1
MAX_FAILED_ATTEMPTS_CAP = 100
DEFAULT_LOCK_WINDOW_SECONDS = 300
MIN_LOCK_WINDOW_SECONDS = 30
MAX_LOCK_WINDOW_SECONDS = 24 * 3600

#: V2-D05 / R-1：账号级全局冷却（跨来源分布式撞库压制）。
#: 触发条件：窗口内失败次数 >= 阈值 **且** 来自 >= 2 个不同来源。
#: 冷却时长很短（默认 60 秒，上限 600 秒），自动过期，绝不永久锁死账号。
DEFAULT_GLOBAL_FAILED_THRESHOLD = 20
MIN_GLOBAL_FAILED_THRESHOLD = 2
MAX_GLOBAL_FAILED_THRESHOLD = 1000
DEFAULT_GLOBAL_COOLDOWN_SECONDS = 60
MIN_GLOBAL_COOLDOWN_SECONDS = 10
MAX_GLOBAL_COOLDOWN_SECONDS = 600


class AuthConfigError(RuntimeError):
    """认证配置非法 —— **进程级**错误，装配层应在启动时直接抛出。"""


def _env_map(environ: Optional[Mapping[str, Any]] = None) -> Mapping[str, Any]:
    return os.environ if environ is None else environ


def _raw(environ: Mapping[str, Any], key: str) -> str:
    value = environ.get(key)
    return "" if value is None else str(value).strip()


def deployment_env(environ: Optional[Mapping[str, Any]] = None) -> str:
    """V2_ENV 的规范化取值；未设置时返回空串（= 非生产）。"""
    return _raw(_env_map(environ), ENV_DEPLOYMENT).lower()


def is_production(environ: Optional[Mapping[str, Any]] = None) -> bool:
    """是否生产环境。只有明确写了 production/prod/live 才算。"""
    return deployment_env(environ) in PRODUCTION_VALUES


def resolve_auth_mode(environ: Optional[Mapping[str, Any]] = None) -> str:
    """解析认证模式，返回 "real" 或 "demo"。

    规则（顺序即契约）：
      1. 未设置 / 空串 -> real（默认拒绝）
      2. 取值不在 AUTH_MODES 内 -> AuthConfigError（拼写错误不得静默回落）
      3. demo + 生产环境 -> AuthConfigError（生产环境禁止演示身份，启动即失败）
    """
    raw = _raw(_env_map(environ), ENV_AUTH_MODE).lower()
    mode = DEFAULT_AUTH_MODE if raw == "" else raw
    if mode not in AUTH_MODES:
        raise AuthConfigError(
            "%s=%r is not a valid auth mode; expected one of %s"
            % (ENV_AUTH_MODE, raw, ", ".join(AUTH_MODES)))
    if mode == AUTH_MODE_DEMO and is_production(environ):
        raise AuthConfigError(
            "%s=demo is forbidden when %s=production: demo identity is a "
            "local-demo-only substitute and must never be enabled in production"
            % (ENV_AUTH_MODE, ENV_DEPLOYMENT))
    return mode


#: 兼容别名：语义与 resolve_auth_mode 完全一致。
auth_mode = resolve_auth_mode


def _int_env(environ: Mapping[str, Any], key: str, default: int,
             minimum: int, maximum: int) -> int:
    raw = _raw(environ, key)
    if raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise AuthConfigError("%s=%r is not an integer" % (key, raw)) from None
    if value < minimum or value > maximum:
        raise AuthConfigError(
            "%s=%d is out of range [%d, %d]" % (key, value, minimum, maximum))
    return value


def session_ttl_seconds(environ: Optional[Mapping[str, Any]] = None) -> int:
    """会话有效期（秒）。默认 8 小时；非整数或越界一律启动失败。"""
    return _int_env(_env_map(environ), ENV_SESSION_TTL, DEFAULT_SESSION_TTL_SECONDS,
                    MIN_SESSION_TTL_SECONDS, MAX_SESSION_TTL_SECONDS)


def max_failed_attempts(environ: Optional[Mapping[str, Any]] = None) -> int:
    """同一用户名连续失败多少次后锁定（默认 5）。"""
    return _int_env(_env_map(environ), ENV_MAX_FAILED_ATTEMPTS,
                    DEFAULT_MAX_FAILED_ATTEMPTS,
                    MIN_FAILED_ATTEMPTS, MAX_FAILED_ATTEMPTS_CAP)


def lock_window_seconds(environ: Optional[Mapping[str, Any]] = None) -> int:
    """失败计数窗口 / 锁定时长（秒，默认 300）。"""
    return _int_env(_env_map(environ), ENV_LOCK_WINDOW, DEFAULT_LOCK_WINDOW_SECONDS,
                    MIN_LOCK_WINDOW_SECONDS, MAX_LOCK_WINDOW_SECONDS)


def global_failed_threshold(environ: Optional[Mapping[str, Any]] = None) -> int:
    """V2-D05 / R-1：账号级全局冷却的窗口内失败阈值（默认 20）。"""
    return _int_env(_env_map(environ), ENV_GLOBAL_FAILED_THRESHOLD,
                    DEFAULT_GLOBAL_FAILED_THRESHOLD,
                    MIN_GLOBAL_FAILED_THRESHOLD,
                    MAX_GLOBAL_FAILED_THRESHOLD)


def global_cooldown_seconds(environ: Optional[Mapping[str, Any]] = None) -> int:
    """V2-D05 / R-1：账号级全局冷却秒数（默认 60，上限 600）。"""
    return _int_env(_env_map(environ), ENV_GLOBAL_COOLDOWN_SECONDS,
                    DEFAULT_GLOBAL_COOLDOWN_SECONDS,
                    MIN_GLOBAL_COOLDOWN_SECONDS,
                    MAX_GLOBAL_COOLDOWN_SECONDS)


def throttle_log_sources(environ: Optional[Mapping[str, Any]] = None) -> bool:
    """V2-D05 / R-1：是否把来源摘要写进日志（默认开；0/false 关闭）。"""
    raw = _raw(_env_map(environ), ENV_THROTTLE_LOG_SOURCES).lower()
    return raw not in ("0", "false", "no", "off")


def describe_auth(environ: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """非敏感配置快照（给 /api/health 与运维看）。不含任何凭据。

    配置非法时**不抛**：健康检查不允许因为配置错误而 500。但启动期的
    resolve_auth_mode() 校验依然必须执行，二者不是互相替代关系。
    """
    try:
        mode = resolve_auth_mode(environ)
    except AuthConfigError as exc:
        return {"mode": None, "valid": False, "error": str(exc),
                "production": is_production(environ)}
    return {
        "mode": mode,
        "valid": True,
        "production": is_production(environ),
        # 会话 TTL 可以公开：它是产品对用户的承诺（"多久需要重新登录"），
        # 公开不降低安全性。
        "session_ttl_seconds": session_ttl_seconds(environ),
        # **不暴露** max_failed_attempts / lock_window_seconds：
        # 匿名 health 端点若公布"失败 5 次锁 300 秒"，等于告诉攻击者
        # 精确的限流边界（先在 4 次内换用户名试探，或按 300 秒节奏重试）。
        # 这两项只在运维 CLI / 管理员视图里可查（见 src/auth/cli.py）。
    }
