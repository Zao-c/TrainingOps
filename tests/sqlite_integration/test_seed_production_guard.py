# -*- coding: utf-8 -*-
"""TO-SEC-01：种子账号注入的生产环境闸门。

背景（真实缺陷）
----------------
`src/auth/config.py` 定义 `PRODUCTION_VALUES = ("production", "prod", "live")`，
但 `src/auth/seed.py` 与 `scripts/seed_learning_demo.py` 各自手写了一份
`("production", "prod")`。两份口径不一致的后果不是"少拦一种写法"，而是
`V2_ENV=live` 时仍然可以往库里写入 5 个共享固定密码 `Test-Passw0rd!2026`
的合成账号 —— 生产环境的账号体系被一行环境变量差异打穿。

本文件锁定两件事：
  1. 判定口径唯一（复用 config.is_production()），覆盖大小写与前后空格；
  2. 拒绝是**真的拒绝**：库里零写入，脚本以非零码退出，而不是只喊一声。

为什么每个用例都要显式删掉 V2_ALLOW_TEST_IDENTITY_SEED
------------------------------------------------------
`tests/conftest.py` 为了让既有用例能种身份，默认设了
`V2_ALLOW_TEST_IDENTITY_SEED=1`。它正是生产闸门上的"应急放行开关"，
不清掉的话所有用例都会走放行分支，测试就变成了自我欺骗。
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest
from sqlalchemy import func, select

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.auth import config as auth_config
from src.auth.models import UserRow
from src.auth.seed import SEED_ALLOW_ENV, SeedRefused, seed_test_identities
from src.persistence.db import Base, make_engine, make_session_factory

#: 必须拦下的生产写法规格：配置里认可的三种 + 大小写/空格变体。
PRODUCTION_SPELLINGS = ("production", "prod", "live", "LIVE", " Production ")

#: 必须照常放行的非生产写法（防止把闸门做成"一律拒绝"）。
NON_PRODUCTION_SPELLINGS = ("", "development", "dev", "test", "staging")


@pytest.fixture()
def Session(tmp_path):
    """每个用例一个全新 SQLite 库：零写入的断言才有意义。"""
    engine = make_engine("sqlite:///" + (tmp_path / "guard.db").as_posix())
    Base.metadata.create_all(engine)
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


def _count_users(session) -> int:
    return int(session.execute(select(func.count()).select_from(UserRow)).scalar())


@pytest.mark.parametrize("env_value", PRODUCTION_SPELLINGS)
def test_seed_refuses_in_production_and_writes_nothing(
        monkeypatch, Session, env_value):
    """生产取值下必须抛 SeedRefused，且数据库零写入。"""
    monkeypatch.delenv(SEED_ALLOW_ENV, raising=False)
    monkeypatch.setenv("V2_ENV", env_value)

    with Session() as session:
        with pytest.raises(SeedRefused):
            seed_test_identities(session)
        # 拒绝发生在任何 INSERT 之前：事务里查不到半条记录。
        assert _count_users(session) == 0

    # 再连一次库，确认没有"回滚前已提交"的漏网写入。
    assert int(Session().execute(
        select(func.count()).select_from(UserRow)).scalar()) == 0


@pytest.mark.parametrize("env_value", NON_PRODUCTION_SPELLINGS)
def test_seed_still_works_outside_production(monkeypatch, Session, env_value):
    """非生产取值必须照常放行：闸门不能宽到把本地演示一起拦死。"""
    monkeypatch.delenv(SEED_ALLOW_ENV, raising=False)
    if env_value:
        monkeypatch.setenv("V2_ENV", env_value)
    else:
        monkeypatch.delenv("V2_ENV", raising=False)

    with Session() as session:
        stats = seed_test_identities(session)
    assert stats["created_users"] == 5


def test_seed_explicit_override_still_allowed_in_production(monkeypatch, Session):
    """应急开关仍是唯一放行方式：显式置位后生产环境可种。

    这条不是"给生产开后门"，而是保证改造没有顺手删掉运维已认可的
    可弃演示部署路径；默认值依然是拒绝。
    """
    monkeypatch.setenv("V2_ENV", "live")
    monkeypatch.setenv(SEED_ALLOW_ENV, "1")

    with Session() as session:
        stats = seed_test_identities(session)
    assert stats["created_users"] == 5


def test_guard_uses_the_single_shared_production_list():
    """口径唯一：种子闸门认的取值集合必须与 config 完全一致。

    若将来有人往 config 里加第四种写法（例如 "prd"），本断言会先红，
    而不是等到某次生产部署才发现种子开关已经失效。
    """
    assert auth_config.PRODUCTION_VALUES == ("production", "prod", "live")
    for spelling in PRODUCTION_SPELLINGS:
        assert auth_config.is_production({"V2_ENV": spelling}) is True


@pytest.mark.parametrize("env_value", PRODUCTION_SPELLINGS)
def test_cli_script_exits_non_zero_in_production(monkeypatch, tmp_path, env_value):
    """脚本入口同样拒绝：非零退出码，且不创建数据库文件。"""
    from scripts import seed_learning_demo

    target = tmp_path / "demo.db"
    monkeypatch.delenv(SEED_ALLOW_ENV, raising=False)
    monkeypatch.setenv("V2_ENV", env_value)
    monkeypatch.setattr(sys, "argv",
                        ["seed_learning_demo.py", "--db", str(target)])

    with pytest.raises(SystemExit) as excinfo:
        seed_learning_demo.main()

    assert excinfo.value.code != 0
    assert not target.exists()


def test_cli_script_runs_in_development(monkeypatch, tmp_path):
    """对照组：开发环境下脚本正常建库，证明上面的非零退出不是"脚本本身坏了"。"""
    from scripts import seed_learning_demo

    target = tmp_path / "demo.db"
    monkeypatch.delenv(SEED_ALLOW_ENV, raising=False)
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setattr(sys, "argv",
                        ["seed_learning_demo.py", "--db", str(target)])

    seed_learning_demo.main()

    assert target.exists()
    # 5 个基础身份 + 本脚本额外追加的 student_c / student_empty = 7。
    with sqlite3.connect(str(target)) as con:
        assert con.execute("select count(*) from users").fetchone()[0] == 7
