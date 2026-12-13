# -*- coding: utf-8 -*-
"""V2-D04-AUTH-RBAC：真实身份认证与权限体系。

模块划分（职责边界，避免互相 import 成环）
------------------------------------------
    config.py     认证模式解析 + 启动期安全闸门（Lead 维护）
    passwords.py  密码哈希（Argon2id / scrypt 回退）        [Agent A]
    tokens.py     会话 token 生成与摘要                     [Agent A]
    models.py     users / auth_sessions / auth_login_attempts [Agent A]
    service.py    AuthService：登录/登出/校验/撤销           [Agent A]
    rbac.py       角色与班级作用域解析                       [Agent B]
    cli.py        安全账号管理 CLI                           [Agent B]
    seed.py       合成测试身份（仅 development/test）        [Agent B]

设计铁律（全模块共同遵守）
--------------------------
1. 身份只有一个来源：服务端会话。客户端传来的 user_id / role / class_scope_ids
   一律不作为授权依据（在 HTTP 边界就 400 拒绝）。
2. 密码只存哈希，绝不存明文，也绝不回显。
3. 会话 token 只存摘要（sha256），库被读走也不能直接拿去冒充。
4. 默认拒绝：没有授权关系就没有权限，不存在"没配置所以放行"。
5. 禁用账号必须立即生效 —— 不是等会话过期。
6. 不读取任何 .env / 密钥文件正文；只用合成测试身份。

为什么 config.py 由 Lead 先写
---------------------------
它是 A/B 都要依赖的公共契约（认证模式、启动闸门）。先落地可以避免
两个 Agent 各自发明一套模式字符串，最后拼不起来。
"""
from .config import (
    AUTH_MODE_DEMO,
    AUTH_MODE_REAL,
    AUTH_MODES,
    AuthConfigError,
    DEFAULT_AUTH_MODE,
    describe_auth,
    deployment_env,
    is_production,
    resolve_auth_mode,
)

__all__ = [
    "AUTH_MODE_DEMO",
    "AUTH_MODE_REAL",
    "AUTH_MODES",
    "AuthConfigError",
    "DEFAULT_AUTH_MODE",
    "describe_auth",
    "deployment_env",
    "is_production",
    "resolve_auth_mode",
]
