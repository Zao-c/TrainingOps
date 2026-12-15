"""Checkpointer factory.

REAL local substitute: SqliteSaver on a file → survives process restart (F07).
Target for production: PostgresSaver (langgraph-checkpoint-postgres) behind an
authorised PostgreSQL instance. Both satisfy the same BaseCheckpointSaver API.

MemorySaver is available for pure in-process unit tests but does NOT prove F07.
"""
from __future__ import annotations
import datetime
import math
import warnings
from typing import Any

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)


def make_checkpointer(path: str = None, *, setup: bool = True):
    """Return a checkpointer object (a context manager when bound to a DB).

    path=None                     → MemorySaver (in-process, NOT valid F07 evidence).
    path="postgresql://..."       → PostgresSaver context-manager (REAL PostgreSQL).
    path="<file>"                 → SqliteSaver context-manager (local substitute).

    Round-9: the PostgreSQL branch exists because HALT-4 required proof that a
    checkpoint really lands in PostgreSQL, not in a SQLite file that merely
    looks similar. PostgresSaver.setup() creates its own tables - it is invoked
    once per context, and is idempotent (CREATE TABLE IF NOT EXISTS).
    """
    if path is None:
        from langgraph.checkpoint.memory import MemorySaver
        return MemorySaver()
    if isinstance(path, str) and path.startswith(("postgresql://", "postgresql+psycopg://", "postgres://")):
        return _postgres_checkpointer(path, setup=setup)
    from langgraph.checkpoint.sqlite import SqliteSaver
    return SqliteSaver.from_conn_string(path)


def _postgres_checkpointer(dsn: str, *, setup: bool = True):
    """Context manager around PostgresSaver.from_conn_string + optional setup().

    psycopg needs a plain libpq DSN: SQLAlchemy's "+psycopg" driver suffix is
    not understood by psycopg.connect(), so it is stripped here.
    """
    conn = str(dsn).replace("postgresql+psycopg://", "postgresql://").replace(
        "postgres://", "postgresql://")
    from contextlib import contextmanager

    @contextmanager
    def _cm():
        from langgraph.checkpoint.postgres import PostgresSaver
        with PostgresSaver.from_conn_string(conn) as saver:
            if setup:
                saver.setup()
            yield saver

    return _cm()


def is_postgres_ref(path: str = None) -> bool:
    """True when the checkpoint target is a PostgreSQL DSN (not a local file)."""
    return isinstance(path, str) and path.startswith(
        ("postgresql://", "postgresql+psycopg://", "postgres://"))


def memory_checkpointer():
    from langgraph.checkpoint.memory import MemorySaver
    return MemorySaver()


# =====================================================================
# TO-04 / SEC-01（轻量内核）：按线程 TTL 过期清理检查点
#
# 问题：关掉学生记忆开关后，LangGraph 检查点仍**永久保留**问题原文。
# 一个已经结束的训练会话，其 q / 学生原话会一直躺在 ckpt 库里，
# 「不记忆」实际上只是不读取，而不是不存在。
#
# 做法：扫描持久化检查点表，按**线程最后一次检查点的时间戳**判定是否过期，
# 到期即整线程幂等删除（checkpoints + writes 两张表都清），使原文无法再从
# 检查点读出。
#
# 三个必须做对的地方：
#   1. 时间来源：优先读检查点 blob 里的 ts（LangGraph 自己写入的真实时刻），
#      其次用 checkpoint_id 的 UUIDv6 时间戳兜底——两者都不依赖「删除时
#      刻」，因此测试可以推进时钟而不必改系统时间；
#   2. 待确认保护：线程最新检查点仍带 __interrupt__ 写，说明它正在等人工
#      确认，删掉就等于把学生卡在流程中间，默认跳过（protect_pending）；
#   3. 幂等：删除后重跑不会报错、不会波及其他线程，返回脱敏审计摘要。
# =====================================================================

#: 按后端区分真实物理表名：
#:   - SqliteSaver 使用 checkpoints + writes；
#:   - PostgresSaver 使用 checkpoints + checkpoint_blobs + checkpoint_writes。
_SQLITE_CHECKPOINT_TABLES = ("checkpoints", "writes")
_PG_CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")

#: LangGraph 把中断标记写在这个 channel 上（实测确认，见 TO-04 报告）。
_INTERRUPT_CHANNEL = "__interrupt__"


def _is_postgres_conn(conn) -> bool:
    return conn.__class__.__module__.startswith("psycopg")


def _checkpoint_schema(conn):
    """Return (writes_table, delete_tables) for the active saver backend."""
    if _is_postgres_conn(conn):
        return "checkpoint_writes", _PG_CHECKPOINT_TABLES
    return "writes", _SQLITE_CHECKPOINT_TABLES


def _connect_checkpoint_db(conn_or_path):
    """接受 sqlite3 连接 / 文件路径 / postgres DSN，统一返回 (conn, close)。

    close() 只在「本函数自己开的连接」上真正关闭，调用方传进来的连接
    由调用方自己负责——清理函数不该悄悄关掉别人的连接。
    """
    if isinstance(conn_or_path, str) and conn_or_path.startswith(
            ("postgresql://", "postgresql+psycopg://", "postgres://")):
        import psycopg  # 仅 PostgreSQL 形态才需要

        dsn = conn_or_path.replace("postgresql+psycopg://", "postgresql://").replace(
            "postgres://", "postgresql://")
        conn = psycopg.connect(dsn)
        return conn, conn.close

    if isinstance(conn_or_path, str):
        import sqlite3

        conn = sqlite3.connect(conn_or_path)
        return conn, conn.close

    return conn_or_path, (lambda: None)


def _placeholder(conn) -> str:
    """psycopg 用 %s，sqlite3 用 ?。"""
    return "%s" if _is_postgres_conn(conn) else "?"


def _checkpoint_timestamp(checkpoint_blob, checkpoint_id):
    """取这个检查点的**真实写入时刻**（UTC，naive 比较用）。

    优先解 blob 里的 ts（PostgresSaver 返回 JSONB dict，SqliteSaver 返回 msgpack bytes）；
    解不出来再用 checkpoint_id 的 UUIDv6 时间戳。
    两条路都失败时返回 None，该检查点不参与过期判定（保守：宁可不删）。
    """
    ts = None
    if isinstance(checkpoint_blob, dict):
        ts = checkpoint_blob.get("ts")
    else:
        try:
            from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

            obj = JsonPlusSerializer().loads_typed(("msgpack", checkpoint_blob))
            if isinstance(obj, dict):
                ts = obj.get("ts")
        except Exception:  # noqa: BLE001 - 解不出来就走兜底，绝不因格式变化崩溃
            ts = None

    if isinstance(ts, str) and ts.strip():
        try:
            parsed = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            pass

    # 兜底：UUIDv6 的前 60 位是 100ns 精度的 Unix 时间戳。
    try:
        compact = str(checkpoint_id).replace("-", "")
        hi = int(compact[0:8], 16)
        mid = int(compact[8:12], 16)
        lo = int(compact[13:16], 16)
        ticks = (hi << 28) | (mid << 12) | lo
        seconds = ticks / 1e7 - 12219292800.0  # UUID epoch 1582-10-15 -> Unix
        return datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=seconds)
    except (ValueError, IndexError):
        return None


def purge_expired_checkpoints(conn_or_path, *, ttl_seconds, now=None,
                              protect_pending=True) -> dict:
    """删除超过 ttl_seconds 未更新的线程检查点。返回脱敏审计摘要。

    conn_or_path   sqlite3 连接 / SQLite 文件路径 / PostgreSQL DSN
    ttl_seconds    线程最后一次检查点距今超过该秒数即视为过期；None/负数
                   表示不清理（返回 0 值摘要，绝不误删）
    now            注入「当前时刻」（UTC naive datetime），便于测试推进时钟
    protect_pending=True 时，最新检查点仍处于在途待人工确认的线程不删

    返回 {purged_threads, protected_pending, remaining_threads}，全部是计数，
    不含 thread_id、不含任何问题原文——它要能安全地进日志与审计。
    """
    empty = {"purged_threads": 0, "protected_pending": 0, "remaining_threads": 0}

    try:
        ttl = float(ttl_seconds)
    except (TypeError, ValueError, OverflowError):
        return dict(empty)
    # NaN 会使年龄比较恒为假，导致所有完成的线程被当成已过期。
    if not math.isfinite(ttl) or ttl < 0:
        return dict(empty)

    current = now
    if current is None:
        current = datetime.datetime.utcnow()
    elif current.tzinfo is not None:
        current = current.astimezone(datetime.timezone.utc).replace(tzinfo=None)

    conn, close = _connect_checkpoint_db(conn_or_path)
    ph = _placeholder(conn)
    writes_table, delete_tables = _checkpoint_schema(conn)
    try:
        cursor = conn.cursor()
        # 每线程的「最新检查点」：checkpoint_id 单调递增（UUIDv6），
        # 因此按 id 排序取第一条即可，不需要依赖任何时间列。
        cursor.execute(
            "SELECT thread_id, checkpoint_id, checkpoint FROM checkpoints "
            "ORDER BY thread_id, checkpoint_id")
        rows = cursor.fetchall()

        latest = {}
        for thread_id, checkpoint_id, blob in rows:
            latest[str(thread_id)] = (str(checkpoint_id), blob)

        expired, protected = [], []
        for thread_id, (checkpoint_id, blob) in latest.items():
            written = _checkpoint_timestamp(blob, checkpoint_id)
            if written is None:
                continue
            if (current - written).total_seconds() <= ttl:
                continue  # 未到期
            if protect_pending:
                cursor.execute(
                    "SELECT COUNT(*) FROM " + writes_table + " WHERE thread_id = " + ph +
                    " AND checkpoint_id = " + ph + " AND channel = " + ph,
                    (thread_id, checkpoint_id, _INTERRUPT_CHANNEL))
                hit = cursor.fetchone()
                if hit and int(hit[0]) > 0:
                    protected.append(thread_id)
                    continue
            expired.append(thread_id)

        for thread_id in expired:
            # 幂等：按后端物理表名全部按 thread_id 删，删不存在的行是 no-op。
            for table in delete_tables:
                cursor.execute(
                    "DELETE FROM " + table + " WHERE thread_id = " + ph,
                    (thread_id,))
        conn.commit()

        cursor.execute("SELECT COUNT(DISTINCT thread_id) FROM checkpoints")
        remaining = cursor.fetchone()
        return {"purged_threads": len(expired),
                "protected_pending": len(protected),
                "remaining_threads": int(remaining[0]) if remaining else 0}
    finally:
        close()
