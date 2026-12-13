"""班级编号的唯一权威表与解析器（Round-10 / A3 收口）。

问题
----
同一个班在系统里曾有三个「真相来源」：

  核心域常量    C1-SYN / C2-SYN                    src/persistence/seed.py
  业务域常量    CLASS-SYN-BUS-1 / CLASS-SYN-BUS-2  src/business/seed.py
  演示页硬编码  CLASS-SYN-BUS-1                    src/api/main_page.py

读路径靠 expand() 兜底还能查到，但**写路径没有收敛**：新插入的业务域行仍然
可能带业务域编号，于是数据库里同一个班同时存在两种字符串值，"同一个班"
永远无法用等值比较表达，教师查询也会因为写的是哪个编号而时通时不通。

规则（v2）
--------
1. 本模块的 CLASS_GROUPS 是唯一权威表；seed 模块的班级常量从这里派生，
   仓库里不允许再出现第二份班级字面量。
2. canonical(cid) 返回该班的**唯一内部班级 ID**（组内第 0 个 = 核心域编号）。
   所有**写入**在落库前必须经过 canonical()，因此新数据只会产生一种编号。
3. expand(cid) 返回该班的全部已知写法，**只用于读取兼容**：
   改造前写入的旧行可能仍然是别名，读侧必须两种写法都能命中。
4. 别名只解决「同一个班的不同写法」，**绝不扩大权限**：授权仍由
   TrustedContext.class_scope_ids 判定（见 src/business/service.py require_class /
   require_teacher）。expand_scope 只给**原本就在作用域内**的班补别名。
5. 未知编号不猜测、不构造，原样返回，交给服务端 require_class / require_teacher
   拒绝。绝不因为「认不出来」就放行或改写成别的班。

为什么放在 contracts 层
----------------------
本模块被 src/persistence/seed.py、src/business/seed.py、src/api/classes.py 与
src/business/{anomaly,booking,service}.py 共同引用。放在 api 层会让
business -> api 产生循环导入；contracts 层不依赖任何业务模块，是唯一安全的公共落点。
"""
from __future__ import annotations

from typing import Iterable, List, Tuple

#: 契约版本。修改规则或表结构时递增；/api/health 与文档都引用它。
CANONICAL_VERSION = "class-aliases-v2"

#: 唯一权威表：同一个班的全部已知编号。
#: 组内第 0 个 = 该班的**唯一内部班级 ID**（canonical）；其余为历史别名。
CLASS_GROUPS: Tuple[Tuple[str, ...], ...] = (
    ("C1-SYN", "CLASS-SYN-BUS-1"),
    ("C2-SYN", "CLASS-SYN-BUS-2"),
)

#: 唯一内部班级 ID 的集合（便捷常量，供校验/枚举使用）。
CANONICAL_IDS: Tuple[str, ...] = tuple(g[0] for g in CLASS_GROUPS)


def group_of(class_id: str) -> Tuple[str, ...]:
    """返回该编号所属的别名组；未知编号返回空元组（不猜）。"""
    cid = str(class_id or "")
    if not cid:
        return ()
    for group in CLASS_GROUPS:
        if cid in group:
            return group
    return ()


def canonical(class_id: str) -> str:
    """任何已知写法 -> 该班唯一的内部班级 ID；未知编号原样返回。

    这是**写入路径必须调用**的函数：库里新行只允许出现组内第 0 个编号。
    """
    group = group_of(class_id)
    return group[0] if group else str(class_id or "")


def expand(class_id: str) -> List[str]:
    """编号 -> 同一班的全部写法（含自己，顺序稳定）。**只用于读取兼容。**

    未知编号返回 [原值]；空值返回 []（调用方应视为参数缺失，而不是"全部"）。
    """
    cid = str(class_id or "")
    if not cid:
        return []
    group = group_of(cid)
    return [cid] + [x for x in group if x != cid]


def expand_scope(scope: Iterable[str]) -> List[str]:
    """作用域 -> 补齐别名后的作用域（逐项展开，去重保序）。

    只对**原本就在作用域内**的班补别名，因此不会让越权请求变成有权。
    """
    out: List[str] = []
    for cid in scope or []:
        for x in expand(cid) or [str(cid)]:
            if x and x not in out:
                out.append(x)
    return out


def to_business(class_id: str) -> str:
    """历史兼容：核心域写法 -> 业务域写法；未知编号原样返回。

    **不要在新代码里用它决定落库值** —— 落库请用 canonical()。
    """
    group = group_of(class_id)
    if len(group) >= 2:
        return group[1]
    return str(class_id or "")


def to_core(class_id: str) -> str:
    """历史兼容别名，等价于 canonical()（业务域写法 -> 核心域写法）。"""
    return canonical(class_id)


def describe() -> dict:
    """自描述（给 /api/health 与文档用；不含任何身份或凭据）。"""
    return {
        "version": CANONICAL_VERSION,
        "rule": "one authoritative group table + one resolver; writes go through "
                "canonical(), reads expand() for legacy rows; unknown ids passed through",
        "canonical_rule": "group[0] is the single internal class id; writes must use canonical()",
        "groups": [list(g) for g in CLASS_GROUPS],
    }
