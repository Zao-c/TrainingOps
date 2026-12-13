"""公共 SQLAlchemy 引擎/会话工厂 —— 唯一实现。

为什么需要这个模块（R22C3 / W2）
--------------------------------
`src/persistence/db.py` 与 `src/business/db.py` 里各有一份
`_sqlite_only_args` / `make_engine` / `make_session_factory`，
**逐字节相同**。它们不能合并的是 `Base`（bounded context 隔离），
但引擎与会话工厂与 Base 无关，重复没有理由。

把这三件搬到这里之后，两个 `db.py` 只保留：

    class Base(DeclarativeBase): ...   # 各自的
    def init_db(engine, seed_fn):      # 用各自的 Base

为什么 `init_db` 不一起搬
--------------------------
它必须调用**对应那个** `Base.metadata.create_all()`。
强行合并只能参数化 Base，反而比两行代码更难读，也更容易传错。

驱动兼容（本轮真实踩到的坑）
----------------------------
本项目只安装 **psycopg v3**（requirements.txt: psycopg==3.2.13），没有 psycopg2。
而 SQLAlchemy 见到裸 `postgresql://` 会去加载 psycopg2 并抛
`ModuleNotFoundError: No module named 'psycopg2'`。

`.env.example` 里 CORE/BIZ/MIG 写的是 `postgresql+psycopg://`（正确），
但 CKPT 写的是裸 `postgresql://`（只给 psycopg 直连用，是正确的）；
如果有人把 CKPT 的写法套到 CORE 上，进程会在建 engine 时崩。

因此 `normalize_pg_url()` 把裸 postgres URL 统一补成 `+psycopg`。
这是**新增的健壮性**，对原本就带 `+psycopg` 的配置零影响。
"""
from __future__ import annotations

from typing import Any, Optional, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

#: 判定"这是不是 PostgreSQL"的前缀集合。
PG_PREFIXES = ("postgresql://", "postgresql+psycopg://", "postgres://")

#: 本环境实际安装的驱动。改这里等于改部署前提，必须同步 requirements.txt。
INSTALLED_PG_DRIVER = "psycopg"


def is_postgres(url: Optional[str]) -> bool:
    """True when the URL points at PostgreSQL (any accepted prefix)."""
    return bool(url) and str(url).startswith(PG_PREFIXES)


def normalize_pg_url(url: str) -> str:
    """把裸 postgres URL 补上 `+psycopg` 驱动后缀。

    为什么必须做：SQLAlchemy 的默认 PG 方言是 psycopg2，而本项目只装 psycopg v3。
    裸 URL 会在 `create_engine()` 里直接抛 ModuleNotFoundError，
    而且报错位置在 SQLAlchemy 内部，很难看出是"驱动没装"而不是"连不上库"。

    已经是 `postgresql+psycopg://` 的 URL 原样返回（幂等）。
    其他协议（sqlite:// 等）也原样返回。
    """
    u = str(url or "")
    if not u.startswith(PG_PREFIXES):
        return u
    # 已经指定了驱动 -> 不动
    if u.startswith("postgresql+"):
        return u
    for bare in ("postgresql://", "postgres://"):
        if u.startswith(bare):
            return "postgresql+" + INSTALLED_PG_DRIVER + "://" + u[len(bare):]
    return u


def sqlite_only_args(url: str) -> dict:
    """check_same_thread 是 sqlite3 专有连接参数。

    传给 psycopg 会从连接池深处抛 TypeError: 'check_same_thread' is an
    invalid keyword argument，很难回溯到本行。所以只在 sqlite URL 上附加。
    """
    if str(url).startswith("sqlite"):
        return {"check_same_thread": False}
    return {}


def make_engine(url: str = "sqlite:///:memory:", *, echo: bool = False):
    """构造 Engine。

    * sqlite `:memory:` -> 共享 StaticPool（多连接测试依赖它）
    * 文件 sqlite / PostgreSQL -> 原样透传，不附加 sqlite 专有参数
    * 裸 postgres URL -> 先补 `+psycopg`（见 normalize_pg_url）
    """
    url = normalize_pg_url(url)
    args = sqlite_only_args(url)
    if url == "sqlite:///:memory:":
        from sqlalchemy.pool import StaticPool
        return create_engine(url, echo=echo, poolclass=StaticPool,
                             connect_args=args)
    return create_engine(url, echo=echo, connect_args=args)


def make_session_factory(engine) -> sessionmaker:
    """构造 sessionmaker。

    autoflush=False：写入时机必须由业务显式控制（幂等键与单事务边界依赖它）。
    expire_on_commit=False：提交后对象仍可读，避免"commit 完再取属性触发 SELECT"
    在只读响应组装阶段意外打库。
    """
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False,
                        class_=Session)


def build(engine_or_url: Any, *, echo: bool = False) -> Tuple[Any, Any]:
    """一次拿到 (engine, session_factory)；传 engine 则直接包一个 factory。

    给需要"引擎+工厂"成对出现的装配点用（V2Application / ExtendedHandlers /
    runner），省掉两行样板，也保证两者绑定的是同一个 engine。
    """
    if isinstance(engine_or_url, str):
        engine = make_engine(engine_or_url, echo=echo)
    else:
        engine = engine_or_url
    return engine, make_session_factory(engine)


__all__ = [
    "PG_PREFIXES", "INSTALLED_PG_DRIVER",
    "is_postgres", "normalize_pg_url", "sqlite_only_args",
    "make_engine", "make_session_factory", "build",
]
