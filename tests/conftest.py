# -*- coding: utf-8 -*-
"""V2-D04：测试环境的认证模式固定为 demo。

为什么必须有这个文件
--------------------
本轮把认证默认模式改成 **real**（安全默认，见 docs/specs/D-04-IDENTITY-CONTRACT.md §2）。
但既有 100+ 单元测试与 D-01/D-02/D-03 的 E2E 脚本都用 `X-Session-Token: demo-* `
这类演示 token 直接构造 TrustedContext。

如果不在这里显式切到 demo 模式，那些测试会在 `app.resolve()` 处
统一得到 401/403 —— 不是因为代码坏了，而是因为"测试用的是演示身份"。

有两种修法：

  方案 1：逐个改测试，让它们真实登录后再跑。
          -> 要改 100+ 处，且测试从"验证业务"退化成"验证认证"，
             真正的业务回归覆盖会被大幅稀释。
  方案 2（采用）：在测试入口显式声明"这是测试环境，用演示身份"。
          -> 一行配置，业务测试保持原样；真实认证由专门的 D-04 测试覆盖。

注意这不是"为了测试通过而放宽生产"：

  * 生产环境（V2_ENV=production）即使设了 V2_AUTH_MODE=demo 也会在
    `resolve_auth_mode()` 里抛 AuthConfigError，进程起不来。
  * 这里的设置只影响 **pytest 进程**。运行真实服务仍是 real 模式。

依赖方向
--------
pytest 会在收集测试前 import 本文件，因此这里的 os.environ 设置
对所有测试模块生效，且先于任何 `V2Application` 构造。
"""
from __future__ import annotations

import os
import sqlite3

import pytest

#: 测试进程内的认证模式。必须在 import src.api.app 之前设置。
os.environ.setdefault("V2_AUTH_MODE", "demo")

#: 测试绝不允许被误认成生产环境（否则 config 闸门会拒绝 demo 模式）。
os.environ.pop("V2_ENV", None)

#: 显式允许测试身份种子（src/auth/seed.py 用它做双保险）。
os.environ.setdefault("V2_ALLOW_TEST_IDENTITY_SEED", "1")


def pytest_configure(config):  # pragma: no cover - 由 pytest 调用
    """把模式写进测试报告头部，避免"看到全绿却不知道跑的是哪种认证"。"""
    config._d04_auth_mode = os.environ.get("V2_AUTH_MODE", "")


@pytest.fixture
def publishing_library(tmp_path, monkeypatch):
    """Exercise document existence and course checks against an isolated catalogue."""
    from src.authz import admin
    from tests.sqlite_integration.test_authz_api import _build

    path = _build(str(tmp_path / "publishing.db"), tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE documents SET course_code='ROB-OFL', course_name='离线编程' "
                   "WHERE course_code='ROB-OP'")
    monkeypatch.setattr(admin, "DEFAULT_LIBRARY_DB", path)
    monkeypatch.setenv("V2_LIBRARY_DB", path)
    return path
