"""SQLAlchemy engine/session setup。SQLite 文件是 LOCAL SUBSTITUTE。

R22C3 / W2：引擎与会话工厂的实现已搬到 `src/persistence/factory.py`
（业务域 `src/business/db.py` 用的是同一份）。本模块现在只保留：

    * 本 bounded context 的 Base
    * init_db（必须用**这个** Base 建表）
    * 向后兼容的导出名

为什么 Base 必须留在这里、且不能与 business 共用：
  合并后 `Base.metadata.create_all()` 会在一个库里建出**两域全部表**，
  破坏库隔离，也让两条 Alembic 链无法各自演进。
  `test_contract6_two_bases_are_distinct` 就钉住这条。
"""
from __future__ import annotations

from sqlalchemy import inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker  # noqa: F401  (re-export)

from .factory import (  # noqa: F401  (re-export for existing importers)
    is_postgres, make_engine, make_session_factory, normalize_pg_url,
    sqlite_only_args,
)


class Base(DeclarativeBase):
    """核心域独占的 DeclarativeBase。绝不与 src/business/db.Base 合并。"""
    pass


def init_db(engine, seed_fn=None) -> None:
    """建表后在同一会话内调用 seed_fn(session) 并 commit。

    这里必须用**核心域的** Base —— 这是它不能与 business 版本合并的唯一原因。
    """
    Base.metadata.create_all(engine)
    # Local SQLite can be bootstrapped without Alembic. Preserve existing
    # difficulty rows when a pre-T3.5 file first opens through this entry point.
    if engine.dialect.name == "sqlite" and "difficulty_records" in Base.metadata.tables:
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            columns = inspect(connection).get_columns("difficulty_records")
            if not any(column["name"] == "escalation_context" for column in columns):
                connection.exec_driver_sql("ALTER TABLE difficulty_records ADD COLUMN escalation_context JSON")
    if seed_fn is not None:
        sf = make_session_factory(engine)
        with sf() as s:
            seed_fn(s)
            s.commit()


__all__ = [
    "Base", "init_db", "make_engine", "make_session_factory",
    "is_postgres", "normalize_pg_url", "sqlite_only_args",
    "Session", "sessionmaker",
]
