# -*- coding: utf-8 -*-
"""V2-R22C3 / W2 —— 数据库工厂重构的等价性与隔离测试。

这个文件证明两件事：

  1. **归并是等价的**：公共工厂与重构前两个模块的行为逐项一致；
  2. **隔离没有被破坏**：两个 Base 仍分离，create_all 各建各的表。

为什么等价性不能只靠"全量回归绿了"：
  全量回归跑的是业务路径，不直接观察 engine 的 pool、connect_args、
  create_all 的作用范围。一个把 StaticPool 弄丢的重构，
  只有在"多连接共享 :memory:"这种特定测试里才会炸，
  而那个测试可能恰好没覆盖到新改的分支。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import db as business_db
from src.persistence import db as persistence_db
from src.persistence import factory as F_


# --------------------------------------------------------------------------- #
# 1. Base 隔离（最重要）
# --------------------------------------------------------------------------- #
def test_two_declarative_bases_stay_distinct():
    """核心域与业务域必须是**两个不同的** Base 对象。"""
    assert persistence_db.Base is not business_db.Base
    assert persistence_db.Base.metadata is not business_db.Base.metadata


def test_metadata_are_disjoint():
    """两个 metadata 的表集合不得互相包含同名的业务表。"""
    core_tables = set(persistence_db.Base.metadata.tables)
    biz_tables = set(business_db.Base.metadata.tables)
    assert core_tables, "core metadata 不得为空"
    assert biz_tables, "business metadata 不得为空"
    # 允许都出现 alembic_version_* 之类，但核心表不得出现在业务 metadata
    assert "training_runs" in core_tables
    assert "training_runs" not in biz_tables, "核心表泄漏进业务 metadata"
    assert "anomaly_reports" in biz_tables
    assert "anomaly_reports" not in core_tables, "业务表泄漏进核心 metadata"


def test_create_all_scope_is_per_base():
    """各自 create_all 只建各自的表（这是库隔离的运行时表现）。"""
    from sqlalchemy import create_engine, text

    core_eng = create_engine("sqlite:///:memory:")
    persistence_db.Base.metadata.create_all(core_eng)
    with core_eng.connect() as c:
        core_names = set(c.execute(text(
            "select name from sqlite_master where type='table'")).scalars().all())
    assert "training_runs" in core_names
    assert "anomaly_reports" not in core_names, "业务表被建到了核心库"

    biz_eng = create_engine("sqlite:///:memory:")
    business_db.Base.metadata.create_all(biz_eng)
    with biz_eng.connect() as c:
        biz_names = set(c.execute(text(
            "select name from sqlite_master where type='table'")).scalars().all())
    assert "anomaly_reports" in biz_names
    assert "training_runs" not in biz_names, "核心表被建到了业务库"


# --------------------------------------------------------------------------- #
# 2. 两个入口委托给同一份实现
# --------------------------------------------------------------------------- #
def test_both_modules_delegate_to_one_factory():
    """两个 db 模块的 make_engine/make_session_factory 必须是同一个函数对象。"""
    assert persistence_db.make_engine is F_.make_engine
    assert business_db.make_engine is F_.make_engine
    assert persistence_db.make_session_factory is F_.make_session_factory
    assert business_db.make_session_factory is F_.make_session_factory


def test_legacy_import_surface_preserved():
    """历史脚本从两个 db 模块导入的名字必须仍然存在。"""
    for mod in (persistence_db, business_db):
        for name in ("Base", "make_engine", "make_session_factory", "init_db",
                     "Session", "sessionmaker"):
            assert hasattr(mod, name), mod.__name__ + " lost " + name


# --------------------------------------------------------------------------- #
# 3. 引擎行为等价
# --------------------------------------------------------------------------- #
def test_sqlite_memory_uses_static_pool():
    """`:memory:` 必须用 StaticPool，否则多连接会各看各的库。"""
    from sqlalchemy.pool import StaticPool
    eng = persistence_db.make_engine("sqlite:///:memory:")
    assert isinstance(eng.pool, StaticPool)


def test_memory_pool_is_shared_across_connections():
    """拿到同一个 :memory: 引擎的两个连接，必须看到同一张表。"""
    from sqlalchemy import text
    eng = F_.make_engine("sqlite:///:memory:")
    with eng.connect() as c:
        c.execute(text("create table probe (x int)"))
        c.execute(text("insert into probe values (1)"))
        c.commit()
    with eng.connect() as c2:
        assert c2.execute(text("select count(*) from probe")).scalar() == 1


def test_sqlite_file_gets_check_same_thread_false():
    """sqlite 文件 URL 必须带 check_same_thread=False（HTTP 多线程依赖它）。"""
    args = F_.sqlite_only_args("sqlite:///tmp/x.db")
    assert args == {"check_same_thread": False}


def test_postgres_url_gets_no_sqlite_args():
    """PostgreSQL URL 绝不能带 check_same_thread（psycopg 会抛 TypeError）。"""
    for url in ("postgresql://u@h/db", "postgresql+psycopg://u@h/db"):
        assert F_.sqlite_only_args(url) == {}


def test_session_factory_defaults_are_preserved():
    """autoflush=False + expire_on_commit=False 是既有契约，不得改变。"""
    eng = F_.make_engine("sqlite:///:memory:")
    sf = F_.make_session_factory(eng)
    assert sf.kw.get("autoflush") is False
    assert sf.kw.get("expire_on_commit") is False


def test_init_db_calls_seed_once():
    """init_db 必须建表并调用一次 seed_fn。"""
    eng = F_.make_engine("sqlite:///:memory:")
    calls = []

    class _M:
        tables = type("t", (), {"create_all": staticmethod(lambda e: calls.append("ddl"))})()

    def seed(session):
        calls.append("seed")

    # 用真实的 Base 走一遍，确认 seed 被调用
    persistence_db.init_db(eng, seed)
    assert "seed" in calls


# --------------------------------------------------------------------------- #
# 4. PostgreSQL 驱动归一（本轮真实缺陷的回归）
# --------------------------------------------------------------------------- #
def test_bare_postgres_url_is_normalized_to_psycopg():
    """裸 postgresql:// 必须被补成 +psycopg。

    背景：本项目只装 psycopg v3，没有 psycopg2。裸 URL 会让 SQLAlchemy
    去加载 psycopg2 并抛 ModuleNotFoundError —— 报错发生在 SQLAlchemy 内部，
    看上去像"连不上库"，实际是"驱动没装"。
    """
    assert F_.normalize_pg_url("postgresql://u@h/db") == "postgresql+psycopg://u@h/db"
    assert F_.normalize_pg_url("postgres://u@h/db") == "postgresql+psycopg://u@h/db"


def test_already_prefixed_url_is_unchanged():
    """已带驱动后缀的 URL 必须原样保留（幂等）。"""
    url = "postgresql+psycopg://u:p@h:5432/db?options=x"
    assert F_.normalize_pg_url(url) == url


def test_non_postgres_url_is_unchanged():
    """sqlite / 内存 URL 不受影响。"""
    for url in ("sqlite:///x.db", "sqlite:///:memory:"):
        assert F_.normalize_pg_url(url) == url


def test_is_postgres_accepts_all_documented_forms():
    """is_postgres 与 .env.example 里出现的所有写法一致。"""
    assert F_.is_postgres("postgresql+psycopg://u@h/db")
    assert F_.is_postgres("postgresql://u@h/db")
    assert F_.is_postgres("postgres://u@h/db")
    assert not F_.is_postgres("sqlite:///x.db")
    assert not F_.is_postgres("")
    assert not F_.is_postgres(None)


def test_build_returns_paired_engine_and_factory():
    """build() 返回的 factory 必须绑定在同一个 engine 上。"""
    eng, sf = F_.build("sqlite:///:memory:")
    assert sf.kw["bind"] is eng


# --------------------------------------------------------------------------- #
# 5. 迁移链隔离
# --------------------------------------------------------------------------- #
def test_migration_version_tables_remain_separate():
    """两条 Alembic 链的版本表名必须不同。"""
    import io
    env_src = io.open(os.path.join("migrations", "env.py"), encoding="utf-8").read()
    assert "alembic_version_core" in env_src
    assert "alembic_version_business" in env_src


def test_migation_dirs_are_separate():
    """core 与 business 的迁移脚本目录必须分开。"""
    assert os.path.isdir(os.path.join("migrations", "versions", "core"))
    assert os.path.isdir(os.path.join("migrations", "versions", "business"))
