"""W1 公共实现（时间 / ID / 用户哈希）。

这些模块只做一件事：把历史上散落的重复实现收拢，且**行为逐字节不变**。
每个函数都注明它服务的历史格式与不可混用的原因——因为这里的"统一"
指的是"消除重复"，不是"改变格式"。
"""
from .hashing import USER_HASH_LEN, user_hash
from .ids import AUTH_ID_HEX_LEN, BUSINESS_ID_HEX_LEN, new_auth_id, new_business_id
from .timeutil import now_iso_utc, now_local_offset, now_local_plain

__all__ = [
    "user_hash", "USER_HASH_LEN",
    "new_business_id", "new_auth_id", "BUSINESS_ID_HEX_LEN", "AUTH_ID_HEX_LEN",
    "now_iso_utc", "now_local_plain", "now_local_offset",
]
