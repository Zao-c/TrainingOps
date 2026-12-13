# -*- coding: utf-8 -*-
"""WP02 / TA-20：预约占用的跨事务互斥原语。

业务问题 business problem
-------------------------
TA-15～TA-19 把「房间 → 工位 → 设备」的层级与半开区间算对了，但**互斥只在应用层**：
`create_resource_booking` 先 SELECT 冲突、再 INSERT。两个连接同时预约同一设备的
重叠时段时，两边都读到「无冲突」，随后各自 INSERT 成功——真实 PostgreSQL 16.9 上
复现为两笔占用并存（scripts/ta20_booking_contention.py 的 case 1 / case 2）。

数据库里的 `uq_booking_hold` 兜不住这件事，因为它约束的是「同一 time_slot 字符串」：
09:00-10:00 与 09:30-10:30 的 time_slot 分别是 `2026-11-09T09:00` 与
`2026-11-09T09:30`，两串不相等，索引自然不拦；整室与其下工位更是连键都不同。

为什么不是「给索引加列」
------------------------
物化一个 hold_key 列再建三列唯一索引，看似更「数据库化」，但它对**不写该列**的
写入方（历史脚本、滚动升级中的旧代码、直接 SQL 造数）一律留空串，于是两条毫不
相干的预约共用 ('', '', time_slot) 键而互撞——TA-17/TA-18 的造数用例当场复现。
表达式索引没有这个问题：它对任何写入方都算出正确的键。因此本模块**不动 schema**，
只补「判定与写入之间」那段没有保护的窗口。

互斥怎么落地
------------
写事务的**第一条语句**就对该资源的整条祖先链取 PostgreSQL 会话级事务锁
（pg_advisory_xact_lock）：

  * 锁按**节点**粒度：整室与其下任一工位/设备共享同一把锁，所以「父先占子」
    与「子占父」必然串行，后到者能看到先到者的占用行并判冲突；
  * 锁按**字典序**获取：两个事务若以相反顺序取同一组锁会死锁，固定顺序只会排队；
  * 兄弟工位也会在共同祖先（房间）上排队，但**排队不等于判冲突**——拿到锁之后
    走的仍是 lineage 判定，兄弟资源互不在对方链上，照样并行成功。

为什么是 advisory lock 而不是 SELECT ... FOR UPDATE
--------------------------------------------------
  FOR UPDATE 只能锁**已存在**的行。预约冲突的本质是「要插入的行与尚不存在的行
  重叠」，没有行可锁；而 LOCK TABLE 会把整张 bookings 串行化，等于放弃并发。
  advisory lock 锁的是业务键（资源节点），既精确又无需改表。

SQLite 的地位（必须写清楚，不能含糊）
------------------------------------
  SQLite 没有 advisory lock。这里用 `BEGIN IMMEDIATE` 让「读冲突 + 写入」落在
  同一个写事务里，多连接下能串行化。但它只是**本地替代**：跨进程/跨机器的强互斥
  只有 PostgreSQL 提供，验收口径见 TASK.md WP02。
"""
from __future__ import annotations

from typing import Iterable, List

from sqlalchemy import text

#: advisory lock 的键命名空间。加前缀是为了避免与将来其他域的锁号撞车
#: （hashtextextended 会把字符串压成 64 位整数，不同前缀几乎不可能相撞）。
LOCK_NAMESPACE = "booking-occupancy:"


def lock_keys(resource_ids: Iterable[str]) -> List[str]:
    """把祖先链规范成去重、去空、**按字典序**排好的锁键列表。

    排序不是装饰：两个事务若以相反顺序取同一组锁就会死锁
    （A 持房间等工位、B 持工位等房间）。固定顺序让它们只会排队。
    """
    seen = {(r or "").strip() for r in resource_ids}
    seen.discard("")
    return sorted(seen)


def acquire_occupancy_locks(session, resource_ids: Iterable[str]) -> str:
    """在当前事务里取得这些资源的互斥权；返回实际使用的方言（便于取证/断言）。

    调用时机：必须是写事务里**业务读之前的第一个动作**。判定之后再拿锁是没有
    意义的——两个事务仍然可以各自先判一次「无冲突」。
    """
    keys = lock_keys(resource_ids)
    if not keys:
        return session.get_bind().dialect.name

    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        for key in keys:
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": LOCK_NAMESPACE + key})
        return dialect

    # SQLite：没有 advisory lock，用写事务把「读冲突 + 写」锁成一段。
    # 已经在写事务里（例如调用方自己 BEGIN IMMEDIATE 过）时忽略错误。
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    except Exception:  # noqa: BLE001
        pass
    return dialect


__all__ = ["LOCK_NAMESPACE", "lock_keys", "acquire_occupancy_locks"]
