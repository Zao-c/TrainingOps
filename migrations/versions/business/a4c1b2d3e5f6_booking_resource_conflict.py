# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P0: 预约资源冲突与生命周期迁移。

Revision ID: a4c1b2d3e5f6
Revises: 92c3f41da314
Create Date: 2026-11-14

本轮要解决的真实缺口
--------------------
V2-CORE-BUSINESS-REBASE 通过 `init_db()` 的 `create_all` 在**全新库**上建出了
`time_slots` 表、`bookings` 的 6 个新列和 `uq_booking_hold` 部分唯一索引；
但**存量库直接升级会缺表/缺列/缺索引**，那轮已如实登记为「待开发」。
本迁移把上述结构差异补齐为可重放的 Alembic 版本。

结构变更（全部为加法，不删列、不改既有列类型）
-----------------------------------------------
1. 新建 `time_slots`（合成时段资源）+ 索引 ix_slot_equipment_date；
2. `bookings` 新增 6 列，全部带服务端默认值以兼容历史行：
   task_version_id / training_run_id / started_at / finished_at /
   released_at / cancelled_at；
3. 新建部分唯一索引 `uq_booking_hold`：
   UNIQUE(equipment_id, time_slot) WHERE status IN
   ('pending','approved','in_use','completed')；
4. 新建 `ix_booking_status`（状态回查与占用池过滤）。

历史数据兼容策略（真实存在的存量风险）
---------------------------------------
存量库可能已经存在「同一 equipment_id + time_slot 的多条占用态预约」
（REBASE 之前无约束时写入）。若直接建唯一索引会失败。本迁移**不静默删数据**：
按 created_at、id 升序保留每组最早的一条占用，其余冲突行降级为 status='cancelled'
并写回 released_at/cancelled_at，同时在 stdout 打印对账行数，供人工复核。
降级动作只针对「占用态」行，released/cancelled/rejected 历史行原样保留。

SQLite 与 PostgreSQL 差异
-------------------------
* 新增列：两库都走 ADD COLUMN（SQLite 允许带常量默认值，不需要 batch 重建），
  避免整表重建导致的历史行/触发器风险；
* 部分唯一索引：SQLite 与 PostgreSQL 都支持 `WHERE` 谓词部分索引，但语法入口不同
  （op.create_index(..., sqlite_where=...) / postgresql_where=...），本迁移两者都传；
* 时间戳列统一 String(32)，与既有 created_at 口径一致，避免时区类型差异。

Downgrade 语义
--------------
只回滚本迁移引入的对象：删部分唯一索引、删 ix_booking_status、删 6 个新列、
删 time_slots。**不恢复**被历史兼容逻辑降级的行（那属于数据修复，不可逆），
这一点在 downgrade 的 docstring 中显式写明，避免误以为可以当备份用。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import text

revision = 'a4c1b2d3e5f6'
down_revision = '92c3f41da314'
branch_labels = None
depends_on = None

#: 占用设备的状态集合。与 src/business/booking.py ALL_HOLDING_STATUSES 同源，
#: 迁移内联一份是刻意的：迁移必须能独立重放，不依赖应用代码的后续改动。
_HOLDING = "('pending','approved','in_use','completed')"

#: 本迁移新增到 bookings 的 6 列（(列名, 类型长度)）。
_NEW_COLS = (
    ("task_version_id", 64),
    ("training_run_id", 64),
    ("started_at", 32),
    ("finished_at", 32),
    ("released_at", 32),
    ("cancelled_at", 32),
)


def _col_names(conn, table):
    insp = sa.inspect(conn)
    return {c["name"] for c in insp.get_columns(table)}


def _index_names(conn, table):
    insp = sa.inspect(conn)
    return {i["name"] for i in insp.get_indexes(table)}


def _table_names(conn):
    insp = sa.inspect(conn)
    return set(insp.get_table_names())


def _dedupe_history(conn) -> int:
    """把存量冲突行降级为 cancelled，返回被降级的行数。

    只在「建部分唯一索引之前」调用；没有冲突时返回 0，不加锁也不改数据。
    """
    dup = conn.execute(text(
        "SELECT equipment_id, time_slot FROM bookings "
        "WHERE status IN " + _HOLDING + " "
        "GROUP BY equipment_id, time_slot HAVING COUNT(*) > 1"
    )).fetchall()
    demoted = 0
    for equipment_id, time_slot in dup:
        rows = conn.execute(text(
            "SELECT id FROM bookings WHERE equipment_id = :e AND time_slot = :t "
            "AND status IN " + _HOLDING + " ORDER BY created_at ASC, id ASC"
        ), {"e": equipment_id, "t": time_slot}).fetchall()
        keep = rows[0][0]
        for (row_id,) in rows[1:]:
            conn.execute(text(
                "UPDATE bookings SET status = 'cancelled', "
                "released_at = :ts, cancelled_at = :ts "
                "WHERE id = :i AND status IN " + _HOLDING
            ), {"ts": "migration-dedupe", "i": row_id})
            demoted += 1
        print("[a4c1b2d3e5f6] dedupe %s @ %s -> keep id=%s, demoted=%d"
              % (equipment_id, time_slot, keep, len(rows) - 1))
    return demoted


def upgrade() -> None:
    conn = op.get_bind()
    tables = _table_names(conn)

    # ---- 1) time_slots（存量库可能已由 create_all 建出） ----
    if 'time_slots' not in tables:
        op.create_table(
            'time_slots',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('slot_id', sa.String(length=96), nullable=False),
            sa.Column('equipment_id', sa.String(length=64), nullable=False),
            sa.Column('date', sa.String(length=16), nullable=False),
            sa.Column('start', sa.String(length=8), nullable=False),
            sa.Column('end', sa.String(length=8), nullable=False),
            sa.Column('capacity', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('status', sa.String(length=16), nullable=False,
                      server_default='open'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('slot_id'),
        )
    if 'ix_slot_equipment_date' not in _index_names(conn, 'time_slots'):
        op.create_index('ix_slot_equipment_date', 'time_slots',
                        ['equipment_id', 'date'], unique=False)

    # ---- 2) bookings 新增 6 列（历史行取常量默认值，不重建表） ----
    existing = _col_names(conn, 'bookings')
    for name, length in _NEW_COLS:
        if name in existing:
            continue
        op.add_column('bookings', sa.Column(
            name, sa.String(length=length), nullable=False, server_default=''))

    # ---- 3) 历史冲突行兼容（必须在建唯一索引之前） ----
    demoted = _dedupe_history(conn)
    print("[a4c1b2d3e5f6] upgrade: history_demoted_rows=%d" % demoted)

    # ---- 4) 部分唯一索引 uq_booking_hold（SQLite/PG 各传各的 where） ----
    idx = _index_names(conn, 'bookings')
    if 'uq_booking_hold' not in idx:
        op.create_index(
            'uq_booking_hold', 'bookings', ['equipment_id', 'time_slot'],
            unique=True,
            sqlite_where=text("status IN " + _HOLDING),
            postgresql_where=text("status IN " + _HOLDING),
        )

    # ---- 5) 状态回查索引 ----
    if 'ix_booking_status' not in _index_names(conn, 'bookings'):
        op.create_index('ix_booking_status', 'bookings', ['status'], unique=False)


def downgrade() -> None:
    """回滚本迁移引入的结构对象。

    WARNING: 不恢复 upgrade 中被降级为 cancelled 的历史冲突行 —— 那是数据修复，
    本迁移不把它当作可由 downgrade 撤销的动作。需要保留原始行请用库级备份。
    """
    conn = op.get_bind()
    idx = _index_names(conn, 'bookings')
    if 'ix_booking_status' in idx:
        op.drop_index('ix_booking_status', table_name='bookings')
    if 'uq_booking_hold' in idx:
        op.drop_index('uq_booking_hold', table_name='bookings')
    existing = _col_names(conn, 'bookings')
    for name, _length in _NEW_COLS:
        if name in existing:
            op.drop_column('bookings', name)
    if 'time_slots' in _table_names(conn):
        if 'ix_slot_equipment_date' in _index_names(conn, 'time_slots'):
            op.drop_index('ix_slot_equipment_date', table_name='time_slots')
        op.drop_table('time_slots')
