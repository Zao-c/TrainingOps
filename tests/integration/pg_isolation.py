# -*- coding: utf-8 -*-
"""R22C4 —— PostgreSQL 测试环境的长期隔离机制（固定专用库 + 精确行清理）。

为什么要换掉 R22C3 的"每用例一个库"
------------------------------------
R22C3 的 fixture 为每个用例 CREATE DATABASE，teardown 再 DROP。理由是实测发现
PostgresSaver 建表不带 schema 前缀，schema 隔离对它无效。这个结论仍然成立，
但**建库-删库**这条路在本机走不通，R22C4 实测再次确认：

    DROP DATABASE  -> ERROR: could not signal for checkpoint: Operation not permitted
    CHECKPOINT     -> ERROR: could not signal for checkpoint: Operation not permitted

即使目标库是空库也一样（实测 65 s 后失败）。这是 Windows 受限沙箱拒绝
postmaster 的 checkpoint 信号，不是 PostgreSQL 配置问题，也不是测试逻辑问题。
后果是每个用例结束时留下 3 个库，R22C3 共留下 70 个临时库（日志可数）。

本模块的替代方案（三条已被实测验证的事实作依据）
------------------------------------------------
1. **固定三个专用库**：r22c4core / r22c4biz / r22c4ckpt。
   一次性建立，反复复用；不再 CREATE/DROP DATABASE。
2. **每个用例独立 thread_id**（前缀 + uuid）。thread_id 是 LangGraph 的天然
   分区键，read/write 全部按 config 里的 thread_id 定位。
3. **按 thread_id 精确删除**（先 writes/blobs，后 checkpoints）。
   实测：删 T1 后 checkpoints 只剩 T2 的 1 条、writes 只剩 T2 的 2 条，
   而 checkpoint_migrations 的 10 条迁移记录**一条没少**。
   checkpoint_migrations 是 saver 的 schema 版本记录，任何情况下都不删。

安全边界
--------
* 清理只发生在"确认是测试库"的库上：库名必须在白名单里，且
  current_database() 必须是白名单库本身（防止误连生产库）。
* 生产库只读：本模块的清理 API 对非白名单库直接 raise，绝不静默跳过。
* 清理失败不静默：写结构化 JSON 告警到 stderr，并记进有界历史，
  供报告与后续批处理读取。
* 目标行范围是显式的 thread_id 列表，且有"只删本次会话产出"的守卫：
  默认只删带测试前缀的 thread_id（除非显式 allow_all=True）。
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# 常量：库名与白名单
# --------------------------------------------------------------------------- #

#: 固定专用测试库（core / biz / ckpt 三域，与生产三域一一对应）。
FIXED_DBS = {
    "core": "r22c4core",
    "biz": "r22c4biz",
    "ckpt": "r22c4ckpt",
}

#: 允许被清理的库名白名单。**只有这三个**。
TEST_DB_WHITELIST = frozenset(FIXED_DBS.values())

#: 历史临时库前缀（仅供显式清理脚本识别，不用于 teardown）。
SCRATCH_DB_PREFIXES = ("r22c3core_", "r22c3biz_", "r22c3ckpt_",
                       "r22c4core_", "r22c4biz_", "r22c4ckpt_")

#: 测试 thread_id 的统一前缀。清理与盘点都依赖它区分"测试产出"。
TEST_THREAD_PREFIX = "r22c4-"

#: checkpoint 侧的清理顺序（先清叶子再清主表）。
CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")

#: **永不删除**的 saver 元数据表。
PRESERVED_TABLES = ("checkpoint_migrations",)


# --------------------------------------------------------------------------- #
# 结构化告警（失败必须可见、可追溯）
# --------------------------------------------------------------------------- #
@dataclass
class CleanupEvent:
    """一次清理的记录（成功或失败），用于报告与故障排查。"""

    scope: str
    database: str
    target: str
    ok: bool
    deleted: Dict[str, int] = field(default_factory=dict)
    error: str = ""
    elapsed_ms: int = 0
    ts: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "scope": self.scope,
            "database": self.database,
            "target": self.target,
            "ok": self.ok,
            "deleted": dict(self.deleted),
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
            "ts": self.ts,
        }


#: 本进程的清理历史（有界，避免长期跑测试时无限增长）。
_EVENTS: List[CleanupEvent] = []
_EVENTS_CAP = 500


def events() -> List[Dict[str, Any]]:
    """本进程全部清理事件（时间顺序）。"""
    return [e.as_dict() for e in _EVENTS]


def failed_events() -> List[Dict[str, Any]]:
    """只返回失败的清理事件——报告里必须能看到这些。"""
    return [e.as_dict() for e in _EVENTS if not e.ok]


def _record(ev: CleanupEvent) -> None:
    if len(_EVENTS) >= _EVENTS_CAP:
        del _EVENTS[0]
    _EVENTS.append(ev)
    if not ev.ok:
        # 结构化告警：一定能被外部脚本 grep 到，绝不静默。
        sys.stderr.write("[r22c4-cleanup] WARNING "
                         + json.dumps(ev.as_dict(), ensure_ascii=False) + chr(10))
        sys.stderr.flush()


# --------------------------------------------------------------------------- #
# 连接与身份核验
# --------------------------------------------------------------------------- #
def _plain(dsn: str) -> str:
    """SQLAlchemy 的 +psycopg 后缀 psycopg.connect 不认，去掉。"""
    return (str(dsn).replace("postgresql+psycopg://", "postgresql://")
            .replace("postgres://", "postgresql://"))


def _connect(dsn: str, database: Optional[str] = None):
    """连到指定库（默认 DSN 自带库），autocommit 便于清理。"""
    import psycopg

    url = _plain(dsn)
    if database:
        head, _, rest = url.partition("://")
        path, sep, query = rest.partition("?")
        host_part, _, _db = path.rpartition("/")
        url = head + "://" + host_part + "/" + database + (sep + query if sep else "")
    return psycopg.connect(url, autocommit=True)


def database_identity(dsn: str) -> Dict[str, Any]:
    """当前连接的真实身份（不信任 DSN 文本，只信服务端回答）。"""
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("select current_database(), current_user, "
                        "inet_server_addr()::text, inet_server_port(), version()")
            db, user, host, port, ver = cur.fetchone()
    return {"database": str(db), "user": str(user), "host": str(host or ""),
            "port": int(port or 0), "version": str(ver).split(",")[0]}


def assert_test_database(dsn: str, *, allowed: Iterable[str] = TEST_DB_WHITELIST) -> str:
    """**清理前的硬闸门**：连上的库必须在白名单里，否则拒绝并抛错。

    为什么不能只信 DSN 文本：DSN 可能被环境变量覆盖、被 fixture 改写。
    唯一可信的是服务端返回的 current_database()。
    """
    ident = database_identity(dsn)
    db = ident["database"]
    allow = set(allowed)
    if db not in allow:
        raise RuntimeError(
            "refusing to clean database " + repr(db)
            + ": not in test whitelist " + repr(sorted(allow))
            + " (production must stay read-only)")
    return db


# --------------------------------------------------------------------------- #
# thread_id 规划：每个用例一个，互不重叠
# --------------------------------------------------------------------------- #
def new_thread_id(label: str = "") -> str:
    """生成本用例专用的 thread_id（带统一前缀，便于精确清理）。"""
    tag = ("-" + str(label)) if label else ""
    return TEST_THREAD_PREFIX + uuid.uuid4().hex[:12] + tag


def is_test_thread(thread_id: str) -> bool:
    return str(thread_id or "").startswith(TEST_THREAD_PREFIX)


@dataclass
class ThreadScope:
    """一次测试的作用域：若干 thread_id。"""

    threads: List[str] = field(default_factory=list)
    label: str = ""

    def add(self, label: str = "") -> str:
        tid = new_thread_id(label or self.label)
        self.threads.append(tid)
        return tid


# --------------------------------------------------------------------------- #
# 精确清理：只删给定 thread_id 的 checkpoint 数据
# --------------------------------------------------------------------------- #
def purge_threads(dsn: str, thread_ids: Sequence[str], *,
                  scope: str = "teardown",
                  allow_all: bool = False) -> CleanupEvent:
    """删除指定 thread_id 的 checkpoint 记录，保留 checkpoint_migrations。

    allow_all=False（默认）时只允许删除带测试前缀的 thread_id，
    防止误传生产 thread_id 把真实会话清掉。
    """
    started = time.time()
    ids = [str(t) for t in thread_ids if str(t)]
    db = ""
    deleted: Dict[str, int] = {}
    try:
        db = assert_test_database(dsn)
        if not ids:
            return CleanupEvent(scope=scope, database=db, target="", ok=True,
                                deleted={}, elapsed_ms=0,
                                ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
        if not allow_all:
            bad = [t for t in ids if not is_test_thread(t)]
            if bad:
                raise RuntimeError(
                    "refusing to purge non-test thread ids: " + repr(bad[:5]))

        with _connect(dsn, db) as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '30s'")
                for table in CHECKPOINT_TABLES:
                    cur.execute("DELETE FROM " + table + " WHERE thread_id = ANY(%s)",
                                (ids,))
                    deleted[table] = int(cur.rowcount or 0)
        ev = CleanupEvent(scope=scope, database=db, target=",".join(ids[:3]),
                          ok=True, deleted=deleted,
                          elapsed_ms=int((time.time() - started) * 1000),
                          ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
    except Exception as exc:  # noqa: BLE001 - 必须记录而不是抛出打断 teardown
        ev = CleanupEvent(scope=scope, database=db or "<unknown>",
                          target=",".join(ids[:3]), ok=False,
                          error=type(exc).__name__ + ": " + str(exc)[:200],
                          elapsed_ms=int((time.time() - started) * 1000),
                          ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
    _record(ev)
    return ev


def purge_business_rows(dsn: str, *, user_ids: Sequence[str] = (),
                        operation_ids: Sequence[str] = (),
                        scope: str = "teardown") -> CleanupEvent:
    """清理业务库中本测试产生的行业务行（按显式 ID 列表，不做全表清空）。"""
    started = time.time()
    db = ""
    deleted: Dict[str, int] = {}
    try:
        db = assert_test_database(dsn)
        with _connect(dsn, db) as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '30s'")
                for table, col, values in (
                        ("difficulty_records", "user_id", user_ids),
                        ("training_runs", "user_id", user_ids),
                        ("anomaly_reports", "reporter_user_id", user_ids)):
                    if not values:
                        continue
                    cur.execute("DELETE FROM " + table + " WHERE " + col + " = ANY(%s)",
                                (list(values),))
                    deleted[table] = int(cur.rowcount or 0)
        ev = CleanupEvent(scope=scope, database=db, target="business", ok=True,
                          deleted=deleted,
                          elapsed_ms=int((time.time() - started) * 1000),
                          ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
    except Exception as exc:  # noqa: BLE001
        ev = CleanupEvent(scope=scope, database=db or "<unknown>", target="business",
                          ok=False, error=type(exc).__name__ + ": " + str(exc)[:200],
                          elapsed_ms=int((time.time() - started) * 1000),
                          ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
    _record(ev)
    return ev


def checkpoint_stats(dsn: str) -> Dict[str, Any]:
    """无删除的规模统计（用于前后对照与报告）。"""
    db = assert_test_database(dsn)
    out: Dict[str, Any] = {"database": db}
    with _connect(dsn, db) as conn:
        with conn.cursor() as cur:
            # saver 表可能尚未建立（首次运行）：缺表不是错误。
            cur.execute("select to_regclass('public.checkpoints') is not null")
            if not cur.fetchone()[0]:
                out.update({"tables": False, "total": {}, "threads": 0})
                return out
            total = {}
            for table in CHECKPOINT_TABLES + PRESERVED_TABLES:
                cur.execute("select count(*) from " + table)
                total[table] = int(cur.fetchone()[0])
            cur.execute("select count(distinct thread_id) from checkpoints")
            out.update({"tables": True, "total": total,
                        "threads": int(cur.fetchone()[0]),
                        "size": _db_size(cur, db)})
    return out


def _db_size(cur, db: str) -> str:
    cur.execute("select pg_size_pretty(pg_database_size(%s))", (db,))
    return str(cur.fetchone()[0])


def migrations_intact(dsn: str) -> Tuple[bool, int]:
    """checkpoint_migrations 迁移记录是否完整（清理后必须为 True）。"""
    db = assert_test_database(dsn)
    with _connect(dsn, db) as conn:
        with conn.cursor() as cur:
            cur.execute("select to_regclass('public.checkpoint_migrations') is not null")
            if not cur.fetchone()[0]:
                return False, 0
            cur.execute("select count(*) from checkpoint_migrations")
            n = int(cur.fetchone()[0])
    return n > 0, n


# --------------------------------------------------------------------------- #
# 历史遗留库盘点与显式清理（只读优先，删除需显式调用）
# --------------------------------------------------------------------------- #
def list_databases(base_dsn: str) -> List[Dict[str, Any]]:
    """列出实例上的库及其大小/归属（只读）。

    用于回答"留下了多少临时库、占多少空间"，不删除任何东西。
    """
    out: List[Dict[str, Any]] = []
    with _connect(base_dsn, "postgres") as conn:
        with conn.cursor() as cur:
            cur.execute("""
                select d.datname,
                       pg_catalog.pg_get_userbyid(d.datdba) as owner,
                       pg_catalog.pg_size_pretty(
                           pg_catalog.pg_database_size(d.datname)) as size,
                       pg_catalog.pg_database_size(d.datname) as bytes,
                       d.datallowconn
                  from pg_catalog.pg_database d
                 order by d.datname
            """)
            for name, owner, size, nbytes, allow in cur.fetchall():
                out.append({"database": str(name), "owner": str(owner),
                            "size": str(size), "bytes": int(nbytes),
                            "connectable": bool(allow),
                            "kind": _classify(str(name))})
    return out


def _classify(name: str) -> str:
    if name in TEST_DB_WHITELIST:
        return "fixed_test_database"
    if name.startswith(SCRATCH_DB_PREFIXES):
        return "legacy_scratch"
    if name in ("postgres",):
        return "maintenance"
    if name.startswith("template"):
        return "template"
    return "other"


def drop_legacy_scratch(base_dsn: str, *, apply: bool = False,
                        timeout_s: int = 15) -> List[Dict[str, Any]]:
    """清理遗留临时库。**需要显式 apply=True**，默认只报告。

    ⚠️ R22C4 实测结论：在本机沙箱里 **DROP DATABASE 不可用**。
       它内部要 postmaster 发 checkpoint 信号，被拒后：
         * 单次调用阻塞 ~65 s 才报 "could not signal for checkpoint";
         * 更严重的是会让实例进入"崩溃恢复中再次被拒"的状态，
           实测把整个 5434 实例拖到起不来（只能换新数据目录重建）。
    因此本函数默认只产出**清理计划**；apply=True 仅保留给
    "有权限的宿主环境"（非本沙箱）使用，并要自行承担上述风险。
    """
    rows = [r for r in list_databases(base_dsn)
            if r["kind"] == "legacy_scratch"]
    results = []
    for row in rows:
        item = {"database": row["database"], "size": row["size"],
                "dropped": False, "error": ""}
        if apply:
            try:
                with _connect(base_dsn, "postgres") as conn:
                    with conn.cursor() as cur:
                        # SET 不接受绑定参数（实测报 SyntaxError: near "$1"），
                        # 这里的值来自本函数签名里的 int，先强制转 int 再拼接。
                        cur.execute("SET statement_timeout = " + str(int(timeout_s)) + "000")
                        cur.execute(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = %s AND pid <> pg_backend_pid()",
                            (row["database"],))
                    with conn.cursor() as cur:
                        cur.execute("DROP DATABASE IF EXISTS " + row["database"])
                item["dropped"] = True
            except Exception as exc:  # noqa: BLE001
                item["error"] = type(exc).__name__ + ": " + str(exc)[:160]
        results.append(item)
    return results


# --------------------------------------------------------------------------- #
# 业务行水位线清理（固定库复用时，行业务表会跨用例累积）
# --------------------------------------------------------------------------- #
#: 各固定库里允许被水位线清理的"测试产出行"表。
#: 只列**服务端按请求写入**的业务表；种子/配置类表（users / equipment /
#: published_tasks / *_grants）不在其中，它们属于库的初始状态，清了就破了。
WATERMARK_TABLES = {
    "core": ("difficulty_records", "audit_records", "training_progress_events",
             "task_claims", "task_review_records"),
    "biz": ("anomaly_reports", "anomaly_verifications", "audit_anomalies",
            "bookings", "audit_bookings", "repair_tickets", "verification_records",
            "audit_verifications"),
}


def row_snapshot(dsn: str, kind: str) -> Dict[str, List[int]]:
    """记录进入用例前各业务表现存的 id 集合（用于"只删本用例新增"）。

    为什么不用 max(id) 水位线（R22C4 实测踩到的坑）
    ------------------------------------------------
    第一次实现记录的是 max(id)，退出时删 id > max(id)。第二轮跑同一个用例时
    difficulty_count 得到 2 而不是 1：上一轮新建的行 id=1 **没有**被删掉。
    原因是 PostgreSQL 的序列在事务/语句回滚时会跳号——表里最大 id 是 1，
    而 difficulty_records_id_seq 的 last_value 已经是 4。于是"新的"行可能拿到
    id 2，而残留的 id=1 落在水位线之内，永远不会被这条规则命中。

    记录**完整 id 集合**再做差集就没有这个假设：无论序列怎么跳，
    "进入时不存在、退出时存在"的行就是本次测试产生的。
    代价是每表多一次 select，相对于建库-删库的 300ms 可以忽略。
    """
    db = assert_test_database(dsn)
    marks: Dict[str, List[int]] = {}
    with _connect(dsn, db) as conn:
        with conn.cursor() as cur:
            for table in WATERMARK_TABLES.get(kind, ()):
                cur.execute("select to_regclass('public." + table + "') is not null")
                if not cur.fetchone()[0]:
                    continue
                cur.execute("select id from " + table)
                marks[table] = [int(r[0]) for r in cur.fetchall()]
    return marks


def purge_new_rows(dsn: str, marks: Dict[str, List[int]], *,
                   kind: str, scope: str = "teardown") -> CleanupEvent:
    """删除进入用例时不存在的行（差集），返回逐表删除数。

    删除条件写成 id <> ALL(快照)，即"只删新增"。空快照时等价于清空该表，
    这是安全的：空快照意味着进入用例前这张表本来就没有行。
    """
    started = time.time()
    db = ""
    deleted: Dict[str, int] = {}
    try:
        db = assert_test_database(dsn)
        with _connect(dsn, db) as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '30s'")
                for table in WATERMARK_TABLES.get(kind, ()):
                    if table not in marks:
                        continue
                    cur.execute("select to_regclass('public." + table + "') is not null")
                    if not cur.fetchone()[0]:
                        continue
                    keep = list(marks[table])
                    if keep:
                        cur.execute("DELETE FROM " + table
                                    + " WHERE id <> ALL(%s)", (keep,))
                    else:
                        cur.execute("DELETE FROM " + table)
                    n = int(cur.rowcount or 0)
                    if n:
                        deleted[table] = n
        ev = CleanupEvent(scope=scope, database=db, target="delta:" + kind,
                          ok=True, deleted=deleted,
                          elapsed_ms=int((time.time() - started) * 1000),
                          ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
    except Exception as exc:  # noqa: BLE001
        ev = CleanupEvent(scope=scope, database=db or "<unknown>",
                          target="delta:" + kind, ok=False,
                          error=type(exc).__name__ + ": " + str(exc)[:200],
                          elapsed_ms=int((time.time() - started) * 1000),
                          ts=time.strftime("%Y-%m-%dT%H:%M:%S"))
    _record(ev)
    return ev



__all__ = [
    "FIXED_DBS", "TEST_DB_WHITELIST", "SCRATCH_DB_PREFIXES", "TEST_THREAD_PREFIX",
    "CHECKPOINT_TABLES", "PRESERVED_TABLES",
    "CleanupEvent", "events", "failed_events",
    "database_identity", "assert_test_database",
    "new_thread_id", "is_test_thread", "ThreadScope",
    "purge_threads", "purge_business_rows", "checkpoint_stats", "migrations_intact",
    "list_databases", "drop_legacy_scratch",
    "WATERMARK_TABLES", "row_snapshot", "purge_new_rows",
]