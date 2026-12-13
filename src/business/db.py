"""业务域（模块 5）的独立持久化底座 / Standalone persistence base。

业务问题 business problem：
  三个辅助业务子域（教师反馈核验、异常报告、预约审批报修）需要各自拥有事务、
  幂等键与审计行；它们与 Agent 核心域 (src.persistence) 是不同 bounded context，
  不允许共用 DeclarativeBase 或跨库外键。

R22C3 / W2：引擎与会话工厂的实现已搬到 `src/persistence/factory.py`
（核心域 `src/persistence/db.py` 用的是同一份）。本模块现在只保留：

    * 业务域独占的 Base
    * init_db（必须用**这个** Base 建表）
    * 向后兼容的导出名

    Base 保持独立不是重复代码，是领域边界：合并会让 create_all() 一次建出
    两个域的全部表，并让两条 Alembic 链无法各自演进。
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker  # noqa: F401

from ..persistence.factory import (  # noqa: F401  (re-export)
    is_postgres, make_engine, make_session_factory, normalize_pg_url,
    sqlite_only_args,
)


class Base(DeclarativeBase):
    """本 bounded context 独占的 DeclarativeBase；绝不 import src.persistence.db.Base。"""
    pass


def init_db(engine, seed_fn: Optional[object] = None) -> None:
    """建表后在同一会话内调用 seed_fn(session) 并 commit。

    必须用**业务域的** Base。
    """
    Base.metadata.create_all(engine)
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
