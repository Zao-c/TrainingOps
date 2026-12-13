"""班级编号统一规则（Round-8 建立 / Round-10 收口为 v2）。

历史问题（第七轮真实 bug 的根因）
------------------------------
同一个班在演示里曾有两个编号：

  核心域（Agent / TrustedContext / 训练事实）  C1-SYN  C2-SYN
  业务域（异常上报 / 预约 / 设备）             CLASS-SYN-BUS-1  CLASS-SYN-BUS-2

历史上靠 _biz_class_id() 与 _with_core_aliases() 两段各写一遍的 if 互相兜底。
每多一处调用点就要重新判断一次「该往哪个方向映射」，结果第七轮的教师队列 403
被误诊成权限 bug，实际是数据命名空间不一致。

Round-10（A3）把**唯一权威表**下沉到 src/contracts/class_ids.py，本模块只做
兼容再导出（历史上 CLS.* 被多处导入，签名保持不变）。

规则（v2）
----------
1. CLASS_GROUPS 是唯一权威说明；不要在任何调用点再写 if class_id == "C1-SYN"。
2. 写入落库前必须 canonical()（组内第 0 个，即 C1-SYN / C2-SYN）。
3. 读取旧行用 expand()（同一班的全部写法），读侧必须两种写法都能命中。
4. 未知编号不猜测、不构造，原样返回，交给服务端 require_class / require_teacher 拒绝。
5. 别名只解决「同一个班的不同写法」，**绝不扩大权限**：授权仍由
   TrustedContext.class_scope_ids 判定（见 src/business/service.py require_class）。
"""
from __future__ import annotations

# Round-10: 唯一权威表已下沉到 contracts 层（business/api 都要引用，放这里会循环导入）。
# 本模块保留原有全部函数名，任何 `from src.api import classes as CLS` 的调用点无需改动。
from src.contracts.class_ids import (  # noqa: F401  (re-export)
    CANONICAL_IDS,
    CANONICAL_VERSION,
    CLASS_GROUPS,
    canonical,
    describe,
    expand,
    expand_scope,
    group_of,
    to_business,
    to_core,
)

__all__ = [
    "CANONICAL_IDS", "CANONICAL_VERSION", "CLASS_GROUPS", "canonical", "describe",
    "expand", "expand_scope", "group_of", "to_business", "to_core",
]
