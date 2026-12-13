# -*- coding: utf-8 -*-
"""TA-16：预约日期列 + 占用键表达式索引。

Revision ID: e2a7c15d9b43
Revises: d7b3e91c4a28
Create Date: 2026-11-22

为什么需要本迁移
----------------
TA-15 的两个 P1 都是结构性的，不能只在服务层打补丁：

1. 跨日误判：冲突判定只比较当天分钟数，11 月 9 日与 11 月 10 日的同一时段
   互相拦截。判定需要日期，但 bookings 没有单独存日期（time_slot 是
   'dateTstart' 的拼接串，不适合做区间比较）。故新增 booking_date。

2. 独立工位约不上：房间/工位预约的 equipment_id 为空串，旧索引
   uq_booking_hold(equipment_id, time_slot) 把两个不同工位当成同一个键
   ('', '2026-11-09T09:00')，第二笔撞唯一约束并冒成 FAIL_DB。
   故把索引键改为表达式：CASE WHEN equipment_id='' THEN resource_id ELSE equipment_id END。

索引语义对照
------------
  设备行 equipment_id 非空 -> 键取 equipment_id，**旧语义完全不变**：
    同一设备同一 time_slot 仍最多一条占用（存量并发探针依赖这一点）。
  房间/工位行 equipment_id 为空 -> 键取 resource_id：
    不同工位各自独立；同一工位同一时段仍排他。

历史数据兼容
------------
  booking_date 默认空串。空串行不参与日期比较，其 start_min/end_min 也是 0/0，
  因此完全不进入区间判定，继续由旧 time_slot 精确相等口径约束。本迁移不改写
  任何历史业务字段。

SQLite 与 PostgreSQL 差异
-------------------------
  表达式索引两库语法一致（都支持 CREATE UNIQUE INDEX ... ON t (expr) WHERE ...）。
  唯一差异是探测方式：SQLAlchemy 的反射会跳过表达式索引（SAWarning），
  因此本迁移统一用 sqlite_master / pg_indexes 的原始 SQL 判断索引是否存在，
  避免「索引已存在却以为没建」的重复创建。

Downgrade 语义
--------------
  删 booking_date、把 uq_booking_hold 还原为两列版本。若降级时已存在同一
  工位的多条同刻占用（升级后才可能写入），还原两列索引会失败；此时迁移直接
  抛错而不静默删数据——这类冲突必须由人工裁定。
"""
from alembic import op
import sqlalchemy as sa


revision = 'e2a7c15d9b43'
down_revision = 'd7b3e91c4a28'
branch_labels = None
depends_on = None

_HOLDING = "('pending','approved','in_use','completed')"
# PostgreSQL 要求表达式索引用括号包住表达式（SQLite 接受裸写法）。
# 两库都加括号，迁移保持单一口径，避免只在其中一个后端语法报错。
_KEY_EXPR = "(CASE WHEN equipment_id = '' THEN resource_id ELSE equipment_id END)"


def _col_names(conn, table):
    insp = sa.inspect(conn)
    return {c["name"] for c in insp.get_columns(table)}


def _index_exists(conn, name):
    """原始 SQL 探测：反射会跳过表达式索引，必须绕开。"""
    dialect = conn.dialect.name
    if dialect == "postgresql":
        sql = "SELECT indexname FROM pg_indexes WHERE indexname = :n"
    else:
        sql = "SELECT name FROM sqlite_master WHERE type='index' AND name = :n"
    return conn.execute(sa.text(sql), {"n": name}).first() is not None


def _backfill_booking_date(conn) -> int:
    """为「有区间但无日期」的历史行从 time_slot 回填日期，返回回填行数。

    为什么回填：TA-15 已能写真实区间（start_min/end_min 非 0），但那时还没有
    booking_date 列。升级只加列不填值，这些行的日期就只剩 time_slot 的前半段。
    服务层虽然也能从 time_slot 推导（effective_booking_date），但让迁移把已知信息
    落到列上，能减少每次判定的分支，也让库里的数据本身自洽。

    只回填**确有区间**的行：真正未登记区间的旧行（0/0）保持空串，其语义是
    「按旧 time_slot 精确相等口径」，不能被追认成区间预约。
    """
    rows = conn.execute(sa.text(
        "SELECT id, time_slot FROM bookings "
        "WHERE (booking_date IS NULL OR booking_date = '') "
        "AND (start_min != 0 OR end_min != 0)"
    )).fetchall()
    filled = 0
    for row_id, time_slot in rows:
        head = (time_slot or "").split("T")[0].strip()
        parts = head.split("-")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            continue
        normalized = "%04d-%02d-%02d" % tuple(int(p) for p in parts)
        conn.execute(sa.text("UPDATE bookings SET booking_date = :d WHERE id = :i"),
                     {"d": normalized, "i": row_id})
        filled += 1
    return filled


def upgrade() -> None:
    conn = op.get_bind()
    added = False
    if 'booking_date' not in _col_names(conn, 'bookings'):
        op.add_column('bookings', sa.Column(
            'booking_date', sa.String(length=16), nullable=False, server_default=''))
        added = True
    filled = _backfill_booking_date(conn)
    print("[e2a7c15d9b43] upgrade: booking_date_backfilled=%d" % filled)

    # 旧两列索引与新表达式索引同名，必须先删后建。
    # 若索引已缺失（例如曾被中断的降级留下），这里会顺带补回——
    # 「已持有当前版本号但缺索引」的库因此有一条可复验的恢复路径。
    if _index_exists(conn, 'uq_booking_hold'):
        op.drop_index('uq_booking_hold', table_name='bookings')
    _ensure_current_index(conn)


def _legacy_conflicts(conn):
    """找出会让「两列 uq_booking_hold(equipment_id, time_slot)」无法建立的行组。

    旧索引的键就是 (equipment_id, time_slot)，**不区分** equipment_id 是否为空。
    两个兄弟工位预约的 equipment_id 都是空串，对旧索引而言同为 ('', '2026-11-09T13:00')
    ——这正是它建不起来的原因。因此预检必须按同一口径分组，不能因为
    equipment_id 为空就跳过（第一版漏了这个条件，被 TA-17 的测试抓出来）。
    """
    return conn.execute(sa.text(
        "SELECT equipment_id, time_slot, COUNT(*) FROM bookings "
        "WHERE status IN " + _HOLDING + " "
        "GROUP BY equipment_id, time_slot HAVING COUNT(*) > 1"
    )).fetchall()


def _ensure_current_index(conn) -> None:
    """幂等确保当前版本应有的表达式索引存在（供 upgrade 与恢复路径复用）。

    只判断「在不在」，不猜测形态：同名索引若已存在就视为当前形态。
    判断形态需要解析 indexdef，跨库文本差异大，容易写出比问题更糟的逻辑。
    """
    if _index_exists(conn, 'uq_booking_hold'):
        return
    op.execute(
        "CREATE UNIQUE INDEX uq_booking_hold ON bookings (" + _KEY_EXPR + ", time_slot) "
        "WHERE status IN " + _HOLDING)


def restore_hold_index(conn) -> str:
    """恢复 uq_booking_hold 到当前版本应有的形态；返回动作描述。

    用于「版本号已是 e2a7c15d9b43 但索引缺失」的库：升级脚本不会再跑，
    必须有一个可复验的显式恢复路径（TA-16 的 P1 要求）。
    """
    if _index_exists(conn, 'uq_booking_hold'):
        return "index already present"
    _ensure_current_index(conn)
    return "index recreated"


def _create_legacy_index(conn, name: str) -> None:
    op.execute(
        "CREATE UNIQUE INDEX " + name + " ON bookings (equipment_id, time_slot) "
        "WHERE status IN " + _HOLDING)


def _switch_hold_index_to_legacy(conn) -> None:
    """把 uq_booking_hold 切成两列旧形态，全过程可重入（见 downgrade 注释）。

    每一步之后数据库都至少有一条同形态约束生效；中断后重新执行会继续收敛。
    只使用 SQLite 与 PostgreSQL 共同支持的 DDL，不做索引改名。
    """
    has_main = _index_exists(conn, 'uq_booking_hold')
    has_tmp = _index_exists(conn, 'uq_booking_hold_legacy')

    if not has_main and not has_tmp:
        # 终点：没有任何约束（例如曾被中断删除过），直接建正式索引。
        _create_legacy_index(conn, 'uq_booking_hold')
        return
    if has_main and has_tmp:
        # 上一次中断留下的并存态：临时索引已经是目标形态，先保住它。
        pass
    if not has_tmp:
        _create_legacy_index(conn, 'uq_booking_hold_legacy')
    # 此时 uq_booking_hold_legacy 一定存在，可以安全删除正式索引。
    if _index_exists(conn, 'uq_booking_hold'):
        op.execute("DROP INDEX uq_booking_hold")
    # 用 CREATE 建正式名，再删临时名；失败时临时索引仍在，约束不断档。
    _create_legacy_index(conn, 'uq_booking_hold')
    if _index_exists(conn, 'uq_booking_hold_legacy'):
        op.execute("DROP INDEX uq_booking_hold_legacy")


def downgrade() -> None:
    conn = op.get_bind()

    # 1) 先做可行性预检：旧索引无法表达的数据一律提前拒绝，
    #    此时数据库**完全未改动**，索引、版本号、数据都保持原状。
    conflicts = _legacy_conflicts(conn)
    if conflicts:
        sample = conflicts[0]
        raise RuntimeError(
            "refusing to downgrade: %d equipment+slot group(s) have multiple "
            "occupying rows (e.g. equipment_id=%r time_slot=%r). The legacy "
            "two-column uq_booking_hold cannot represent them; nothing was "
            "changed." % (len(conflicts), sample[0], sample[1]))

    # 2) 索引切换。目标形态：uq_booking_hold = (equipment_id, time_slot) 两列部分唯一。
    #
    #    TA-17 在这里用了 `ALTER INDEX ... RENAME`，那是 PostgreSQL 语法；SQLite 会直接
    #    报 `near "INDEX": syntax error`。改名失败时正式索引已被删除，于是留下
    #    「新版号 + 旧临时索引」，再跑 repair 又只补正式索引、不清临时索引，最终两条
    #    约束并存 → 兄弟工位同刻一笔成功一笔 FAIL_DB。
    #
    #    现在的做法不依赖任何一方的事务语义，而是**让每一步都可重入**：
    #      a. 若已无索引，直接按目标形态建好（幂等终点）；
    #      b. 否则先建同形态的临时索引 uq_booking_hold_legacy（不同名，不冲突）；
    #      c. 删掉现行索引；
    #      d. 用 CREATE INDEX 建正式索引。
    #    任何一步失败，库里都**至少还有一条**同形态的有效约束；重新执行会从当前状态
    #    继续收敛到目标。全程只用 SQLite 与 PostgreSQL 都支持的 DDL 语句。
    _switch_hold_index_to_legacy(conn)

    if 'booking_date' in _col_names(conn, 'bookings'):
        op.drop_column('bookings', 'booking_date')
