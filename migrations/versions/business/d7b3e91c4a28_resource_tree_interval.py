# -*- coding: utf-8 -*-
"""WP02 / TA-15：资源树（房间 → 工位 → 设备）与预约半开区间列。

Revision ID: d7b3e91c4a28
Revises: a4c1b2d3e5f6
Create Date: 2026-11-22

背景
----
a4c1b2d3e5f6 把预约收敛成「同一设备同一时段排他」，靠 uq_booking_hold 部分唯一
索引兜底。那条约束只认得「设备 + time_slot 精确相等」，无法表达：
  * 整室/工位被占用时，其下设备也中断（父先占子 / 子占父）；
  * 半开区间重叠（09:00-10:00 与 09:30-10:30），以及相邻不算冲突。

结构变更（全部为加法，不删列、不改既有列类型、不动既有索引）
--------------------------------------------------------------
1. 新建 resource_nodes：room/workstation 节点树 + equipment 挂载点；
2. bookings 新增 3 列，全部带常量默认值以兼容历史行：
   start_min / end_min / resource_id，默认 0/0/空串。
   历史行因此保持「未登记区间」语义，冲突判定退回旧口径。

为什么不改 uq_booking_hold
--------------------------
  该索引仍是有价值的安全网：它保证「同一设备同一 time_slot」在数据库层最多一条
  占用行。新口径在其之上做区间与树判定；两者不冲突，也都不删除。删除它会让
  存量单设备预约的并发互斥失效（已有 3 项 PG 并发探针依赖它）。

SQLite 与 PostgreSQL 差异
-------------------------
  新增列统一走 ADD COLUMN + 常量 server_default，两库都不需要整表重建。
  新增索引两库语法一致，无需分支。

Downgrade 语义
--------------
  只回滚本迁移引入的对象：删 3 个新列与 resource_nodes 表。区间列里的数据随列
  一起丢弃，属于结构回滚的正常代价；需要保留请先做库级备份。
"""
from alembic import op
import sqlalchemy as sa


revision = 'd7b3e91c4a28'
down_revision = 'a4c1b2d3e5f6'
branch_labels = None
depends_on = None

#: 本迁移新增到 bookings 的 3 列（(列名, 类型, 长度, 服务器默认值)）。
_NEW_COLS = (
    ("start_min", sa.Integer, None, "0"),
    ("end_min", sa.Integer, None, "0"),
    ("resource_id", sa.String, 64, ""),
)


def _col_names(conn, table):
    insp = sa.inspect(conn)
    return {c["name"] for c in insp.get_columns(table)}


def _index_names(conn, table):
    insp = sa.inspect(conn)
    return {i["name"] for i in insp.get_indexes(table)}


def _table_names(conn):
    return set(sa.inspect(conn).get_table_names())


def upgrade() -> None:
    conn = op.get_bind()
    tables = _table_names(conn)

    # ---- 1) resource_nodes（存量库可能已由 create_all 建出，幂等） ----
    if 'resource_nodes' not in tables:
        op.create_table(
            'resource_nodes',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('node_id', sa.String(length=64), nullable=False),
            sa.Column('class_id', sa.String(length=64), nullable=False),
            sa.Column('kind', sa.String(length=16), nullable=False),
            sa.Column('name', sa.String(length=128), nullable=False),
            sa.Column('parent_id', sa.String(length=64), nullable=False, server_default=''),
            sa.Column('status', sa.String(length=32), nullable=False, server_default='available'),
            sa.Column('equipment_parent_id', sa.String(length=64), nullable=False, server_default=''),
            sa.Column('created_at', sa.String(length=32), nullable=False, server_default=''),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('node_id'),
        )
    existing_idx = _index_names(conn, 'resource_nodes')
    for name, cols in (("ix_resource_node_parent", ['parent_id']),
                       ("ix_resource_node_class", ['class_id', 'kind']),
                       ("ix_resource_node_equipment", ['equipment_parent_id'])):
        if name not in existing_idx:
            op.create_index(name, 'resource_nodes', cols, unique=False)

    # ---- 2) bookings 新增 3 列（历史行取常量默认值，不重建表） ----
    existing = _col_names(conn, 'bookings')
    for name, type_, length, default in _NEW_COLS:
        if name in existing:
            continue
        col = sa.Column(name, type_(length) if length else type_(),
                        nullable=False, server_default=default)
        op.add_column('bookings', col)

    # ---- 3) 区间回查索引：按资源 + 日期找占用行 ----
    if 'ix_booking_resource' not in _index_names(conn, 'bookings'):
        op.create_index('ix_booking_resource', 'bookings',
                        ['resource_id', 'start_min'], unique=False)


def downgrade() -> None:
    """回滚本迁移引入的结构对象（区间列数据随列丢弃）。"""
    conn = op.get_bind()
    if 'ix_booking_resource' in _index_names(conn, 'bookings'):
        op.drop_index('ix_booking_resource', table_name='bookings')
    existing = _col_names(conn, 'bookings')
    for name, _type, _length, _default in _NEW_COLS:
        if name in existing:
            op.drop_column('bookings', name)
    if 'resource_nodes' in _table_names(conn):
        for name in ("ix_resource_node_parent", "ix_resource_node_class",
                     "ix_resource_node_equipment"):
            if name in _index_names(conn, 'resource_nodes'):
                op.drop_index(name, table_name='resource_nodes')
        op.drop_table('resource_nodes')
