# -*- coding: utf-8 -*-
"""R22C3 —— 真实 PostgreSQL 测试层（与 SQLite 层并列，互不替代）。

三条经过实测的硬约束（每一条都是踩坑后写下的）
------------------------------------------------

1. **必须显式传 DSN，并在运行期证明后端**。
   现有安全测试的 fixture 传的是文件路径，即使设了 V2_PG_CORE_DSN，
   checkpoint 仍然是文件，make_checkpointer 依然选 SqliteSaver。
   所以"设了 DSN"不等于"跑在 PG 上"，必须查询 current_database() 才作数。

2. **环境变量要"改完还原"，不能 pop**。
   最初写成 finally: os.environ.pop(...)，结果第一条测试跑完后续测试的
   V2_PG_* 就没了，core 静默回退 SQLite 而 ckpt 仍是 PG，
   变成"混合后端"，失败信息完全误导。

3. **PostgresSaver 不支持 search_path 隔离**（这条最关键，实测得到）。
   PostgresSaver.setup() 建表时**不带 schema 前缀**，表一律落在 public：

       public | checkpoint_migrations
       public | checkpoints
       public | checkpoint_blobs
       public | checkpoint_writes

   即使 DSN 里写了 options=-csearch_path%3D<schema>，
   连接级 current_schema() 确实是那个 schema，但建表用的是 public。
   因此**不能靠 schema 隔离 checkpoint**，必须每个用例用**独立的数据库**。

   代价是建库比建 schema 慢（约 200–400ms），换来的是真隔离。
   这是唯一正确的选择：假装隔离会让测试之间互相污染，
   而污染出来的"通过"比失败更危险。
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager

import pytest

PG_ENV = {
    "core": "V2_PG_CORE_DSN",
    "biz": "V2_PG_BIZ_DSN",
    "ckpt": "V2_PG_CKPT_DSN",
}


def pg_dsn(kind: str) -> str:
    """读取某一域的 DSN；未配置返回空串（调用方据此 skip）。"""
    return (os.environ.get(PG_ENV[kind]) or "").strip()


def _plain(url: str) -> str:
    """去掉 SQLAlchemy 驱动后缀：libpq/psycopg 不认 +psycopg。"""
    return (url.replace("postgresql+psycopg://", "postgresql://")
               .replace("postgres://", "postgresql://"))


def has_real_postgres() -> bool:
    """三域 DSN 是否齐全（缺一不可，避免"半 PG"证据）。"""
    return all(pg_dsn(k) for k in PG_ENV)


SKIP_NO_DSN = (
    "real PostgreSQL gated: V2_PG_CORE_DSN / V2_PG_BIZ_DSN / V2_PG_CKPT_DSN "
    "not all set -> NOT PERFORMED (SQLite results are NOT PostgreSQL evidence)"
)

requires_pg = pytest.mark.skipif(not has_real_postgres(), reason=SKIP_NO_DSN)


def assert_real_postgres(engine_or_session, *, label: str = "") -> dict:
    """**运行期证明**后端是 PostgreSQL，返回可记录的诊断信息。

    "我配了 DSN" 和 "我真的连到了 PG" 是两件事，只有查询能区分。
    """
    from sqlalchemy import text

    is_engine = hasattr(engine_or_session, "connect")
    conn_cm = engine_or_session.connect() if is_engine else engine_or_session
    with conn_cm as conn:
        row = conn.execute(text(
            "select current_database(), current_user, version()"
        )).first()
    db, user, ver = str(row[0]), str(row[1]), str(row[2])
    if not ver.lower().startswith("postgresql"):
        raise AssertionError(label + " backend is not PostgreSQL: " + ver[:80])
    return {"label": label, "database": db, "user": user,
            "version": ver.split(",")[0]}


#: 清理失败、待会话结束时统一收尾的临时库（可见，不静默）。
_LEFTOVER: "set[str]" = set()


def leftovers() -> "set[str]":
    """本次会话尚未成功删除的临时库。"""
    return set(_LEFTOVER)


def _db_name(prefix: str) -> str:
    return prefix + "_" + uuid.uuid4().hex[:12]


def _admin_conn(dsn: str):
    """连到维护库（postgres），用于 CREATE/DROP DATABASE。"""
    import psycopg
    return psycopg.connect(_plain(dsn), autocommit=True)


def _swap_database(dsn: str, dbname: str) -> str:
    """把 DSN 的库名换成 dbname，保留驱动后缀与参数。"""
    # postgresql+psycopg://user@host:port/OLD?opts  ->  .../NEW?opts
    head, _, rest = str(dsn).partition("://")
    if "?" in rest:
        path_part, _, query = rest.partition("?")
        query = "?" + query
    else:
        path_part, query = rest, ""
    host_part, _, _db = path_part.rpartition("/")
    return head + "://" + host_part + "/" + dbname + query


@contextmanager
def scratch_database(base_dsn: str, *, prefix: str):
    """建一个临时数据库，用完 DROP。

    为什么不是 schema：PostgresSaver 建表不带 schema 前缀，
    一律落 public（实测确认），schema 隔离对它无效。
    """
    name = _db_name(prefix)
    admin = _admin_conn(base_dsn)
    created = False
    try:
        with admin.cursor() as cur:
            cur.execute("CREATE DATABASE " + name)
        created = True
        yield name
    finally:
        # V2_PG_KEEP_SCRATCH=1 -> 跳过 DROP：用于本机沙箱环境，
        # 那里 DROP DATABASE 会挂起（发不出 checkpoint 信号）。
        # 保留临时库由外部批处理清（见 R22C3-TEST-RESULT.md §清理）。
        if created and os.environ.get("V2_PG_KEEP_SCRATCH") != "1":
            # 清理策略：尽力而为 + 记录，不因为清理失败而把绿色测试判红。
            #
            # 实测到的两个 Windows/PG 组合问题：
            #   1) ObjectInUse       —— 应用连接池还开着，需先 engine.dispose()
            #   2) could not signal for checkpoint: Operation not permitted
            #      —— DROP DATABASE 内部要发 checkpoint 信号，在受限沙箱里被拒。
            # 第 2 条是环境限制，不是测试逻辑问题；把它当成测试失败会掩盖真实结论。
            #
            # 因此：清理失败 -> 打印警告 + 记到 _LEFTOVER，由会话结束时的
            # 汇总任务统一收尾。**绝不静默**（第一版 except: pass 留下 30+ 库）。
            # 实测约束（本机真实环境，见 R22C3-FINAL）：
            #   CREATE DATABASE ~0.5s
            #   DROP DATABASE   可能挂起 >60s —— Windows 沙箱拒绝
            #     "could not signal for checkpoint: Operation not permitted"
            # 所以清理必须有**服务端硬超时**，绝不能让 teardown 阻塞整个会话。
            for _attempt in range(2):
                try:
                    with admin.cursor() as cur:
                        cur.execute("SET statement_timeout = '20s'")
                        cur.execute(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
                    with admin.cursor() as cur:
                        cur.execute("SET statement_timeout = '20s'")
                        cur.execute("DROP DATABASE IF EXISTS " + name)
                    _LEFTOVER.discard(name)
                    break
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    try:
                        admin.rollback()
                    except Exception:
                        pass
                    import time as _t
                    _t.sleep(0.5)
            else:
                _LEFTOVER.add(name)
                import sys as _sys
                _sys.stderr.write(
                    "[r22c3] WARNING could not drop scratch database " + name
                    + " (" + type(last).__name__ + "); queued for final cleanup\n")
        elif created:
            _LEFTOVER.add(name)
        admin.close()


def _set_env(core_db: str, biz_db: str, ckpt_db: str):
    os.environ["V2_PG_CORE_DSN"] = _swap_database(pg_dsn("core"), core_db)
    os.environ["V2_PG_BIZ_DSN"] = _swap_database(pg_dsn("biz"), biz_db)
    os.environ["V2_PG_CKPT_DSN"] = _swap_database(pg_dsn("ckpt"), ckpt_db)


def _dispose(app) -> None:
    """释放应用持有的连接池。**DROP DATABASE 之前必须做。**

    真实报错（本轮踩到）：
        ObjectInUse: database "..." is being accessed by other users
        DETAIL: There is 1 other session using the database.

    原因：SQLAlchemy 的 engine 会把连接放进 pool 并保持打开，
    pg_terminate_backend 踢不掉"属于 pool 但空闲"的连接，
    于是 DROP 一直失败。dispose() 会真正关闭它们。
    """
    for attr in ("engine",):
        eng = getattr(app, attr, None)
        if eng is not None:
            try:
                eng.dispose()
            except Exception:
                pass
    ext = getattr(app, "extended", None)
    bus = getattr(ext, "bus_engine", None) if ext is not None else None
    if bus is not None:
        try:
            bus.dispose()
        except Exception:
            pass


def _restore_env(saved):
    for key, val in saved.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


@contextmanager
def pg_app(tmp_path, *, need_ckpt: bool = True):
    """装配一个**真实跑在 PostgreSQL 上**的 V2Application。

    core / biz / ckpt 各用一个独立临时数据库，测试结束全部 DROP。
    """
    from src.api.app import V2Application

    saved = {k: os.environ.get(k) for k in PG_ENV.values()}
    with scratch_database(pg_dsn("core"), prefix="r22c3core") as core_db, \
         scratch_database(pg_dsn("biz"), prefix="r22c3biz") as biz_db, \
         scratch_database(pg_dsn("ckpt"), prefix="r22c3ckpt") as ckpt_db:
        _set_env(core_db, biz_db, ckpt_db)
        try:
            ckpt_path = (os.environ["V2_PG_CKPT_DSN"] if need_ckpt
                         else str(tmp_path / "ckpt.db"))
            app = V2Application(core_db and os.environ["V2_PG_CORE_DSN"],
                                ckpt_path,
                                str(tmp_path / "trace.jsonl"))
            yield app
        finally:
            _dispose(app)
            _restore_env(saved)


@contextmanager
def pg_schemas():
    """开三个独立临时数据库；yield 名字元组（沿用旧名以少改调用方）。"""
    with scratch_database(pg_dsn("core"), prefix="r22c3core") as c, \
         scratch_database(pg_dsn("biz"), prefix="r22c3biz") as b, \
         scratch_database(pg_dsn("ckpt"), prefix="r22c3ckpt") as k:
        yield (c, b, k)


@contextmanager
def pg_app_on(tmp_path, dbs, *, trace_name: str = "trace.jsonl"):
    """在**指定的**数据库上装配 app（用于模拟进程重启）。"""
    from src.api.app import V2Application

    core_db, biz_db, ckpt_db = dbs
    saved = {k: os.environ.get(k) for k in PG_ENV.values()}
    _set_env(core_db, biz_db, ckpt_db)
    try:
        yield V2Application(os.environ["V2_PG_CORE_DSN"],
                            os.environ["V2_PG_CKPT_DSN"],
                            str(tmp_path / trace_name))
    finally:
        _restore_env(saved)


@pytest.fixture()
def pg_evidence():
    """收集本次运行的真实后端信息，供报告引用。"""
    yield {}


__all__ = [
    "pg_dsn", "has_real_postgres", "requires_pg", "SKIP_NO_DSN",
    "assert_real_postgres", "scratch_database", "pg_app", "pg_schemas",
    "pg_app_on", "pg_evidence",
]
