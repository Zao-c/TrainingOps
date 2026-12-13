"""统一时间格式：三种历史格式，各自具名，互不混用。

为什么不是"一个 now()"
---------------------
本仓库历史上存在**三种**时间字符串格式，它们分别服务于不同的存储介质与
消费方。把它们强行统一成一种，会静默改变数据库里已有的文本格式，
进而破坏字符串排序、跨表比对与历史数据读取。

因此本模块提供**三个具名函数**，每个对应一种既有格式，并保证与迁移前
逐字节一致（tests/unit/test_r22c2_w1_equivalence.py 用正则+时区语义断言）。

| 函数 | 格式 | 示例 | 用途域 |
|---|---|---|---|
| now_iso_utc | ISO-8601，UTC，秒级 | 2026-11-18T19:04:27+00:00 | 核心库 created_at |
| now_local_plain | 本地时间，无时区后缀 | 2026-11-18 19:04:27 | 教学资产库 sqlite 文本列 |
| now_local_offset | 本地时间，带数字偏移 | 2026-11-18 19:04:27+0800 | 授权登记记录 |

选错函数的后果不是异常，而是**排序与比对悄悄出错**，所以每个调用点都必须
保留它原本的格式，不能"统一成更好的那个"。
"""
from __future__ import annotations

from datetime import datetime, timezone

#: ISO-8601 UTC，秒级精度。带 +00:00 偏移（不是 Z）。
ISO_UTC_TIMESPEC = "seconds"

#: 本地时间格式（无时区）。
LOCAL_PLAIN_FORMAT = "%Y-%m-%d %H:%M:%S"

#: 本地时间格式（带 %z 数字偏移，如 +0800）。
LOCAL_OFFSET_FORMAT = "%Y-%m-%d %H:%M:%S%z"


def now_iso_utc() -> str:
    """A 组：ISO-8601 UTC 秒级，形如 2026-11-18T19:04:27+00:00。

    用途：核心库（core.db）的 created_at / updated_at 文本列。
    选它是因为历史行全部是这个形状，改成别的会让既有行与新行无法比较。
    """
    return datetime.now(timezone.utc).isoformat(timespec=ISO_UTC_TIMESPEC)


def now_local_plain() -> str:
    """B 组：本地时间，无时区后缀，形如 2026-11-18 19:04:27。

    用途：教学资产库（sqlite 文本列）。该库的既有行不带时区，
    补上时区会让"旧行 < 新行"的字符串比较产生错序。
    """
    return datetime.now().astimezone().strftime(LOCAL_PLAIN_FORMAT)


def now_local_offset() -> str:
    """C 组：本地时间，带数字偏移，形如 2026-11-18 19:04:27+0800。

    用途：授权登记记录。保留偏移是因为同一份登记可能来自不同时区的维护机。
    """
    return datetime.now(timezone.utc).astimezone().strftime(LOCAL_OFFSET_FORMAT)


__all__ = [
    "now_iso_utc", "now_local_plain", "now_local_offset",
    "ISO_UTC_TIMESPEC", "LOCAL_PLAIN_FORMAT", "LOCAL_OFFSET_FORMAT",
]
