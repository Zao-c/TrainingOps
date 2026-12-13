"""合成种子数据 / Fully synthetic seed for the business bounded context.

业务问题 business problem:
  辅助业务域需要可复现的本地测试数据：班级、学生、教师、设备。
  ALL values here are 100% SYNTHETIC strings defined in code — no real student
  info, no credentials, no real teaching material, no asset inventory reads.

LOCAL SUBSTITUTE: 纯 SQLite 行，非真实学校数据，也非生产数据。
"""
from ..contracts.class_ids import CANONICAL_IDS
from .models import EquipmentRow, TimeSlotRow

# Round-10 / A3: 业务域**不再使用自己的班级编号**。库里新写入的 class_id 一律是
# 唯一内部班级 ID（C1-SYN / C2-SYN），旧行的 CLASS-SYN-BUS-* 由 class_ids.expand()
# 在读路径兼容。这里从 CANONICAL_IDS 派生，保证与核心域等值可比。
_CLASS_1, _CLASS_2 = CANONICAL_IDS[0], CANONICAL_IDS[1]

# 全部为代码内定义的合成字符串；"SYN-BUS" 前缀便于识别。
SYN_BUS = {
    "tenant": "TENANT-SYN-BUS",
    "class_1": _CLASS_1,
    "class_2": _CLASS_2,
    "student_a": "USER-SYN-BUS-STU-A",
    "student_b": "USER-SYN-BUS-STU-B",
    "teacher": "USER-SYN-BUS-TEACH-1",
    "equipment_1": "EQ-SYN-BUS-001",
    "equipment_2": "EQ-SYN-BUS-002",
    "equipment_3": "EQ-SYN-BUS-003",
}

# 兼容别名：测试与主 agent 可用 seed_business / SYN_BUS 或 SYN
SYN = SYN_BUS


def seed_business(session) -> None:
    """写入 2 班 / 2 学生 / 1 教师 / 3 设备 / 0 预约 / 0 工单。

    只插入 EquipmentRow（其余实体是身份/字典常量，存于 SYN_BUS，
    由 TrustedContext.from_session 注入，不落入本域数据库）。
    """
    rows = [
        EquipmentRow(equipment_id=SYN_BUS["equipment_1"], class_id=SYN_BUS["class_1"],
                     name="合成设备-示教机械臂-A", status="available"),
        EquipmentRow(equipment_id=SYN_BUS["equipment_2"], class_id=SYN_BUS["class_1"],
                     name="合成设备-视觉工位-B", status="available"),
        EquipmentRow(equipment_id=SYN_BUS["equipment_3"], class_id=SYN_BUS["class_2"],
                     name="合成设备-装配台-C", status="available"),
    ]
    session.add_all(rows)
    # V2-CORE-BUSINESS-REBASE：100% 合成时段（3 台模拟设备 x 3 天 x 2 时段 = 18 条）。
    # 仅描述模拟设备，不驱动任何真实硬件；日期/时间/容量全是代码内合成常量。
    from .booking_slots import build_time_slot
    dates = ("2026-11-09", "2026-11-10", "2026-11-11")
    windows = (("08:00", "09:00"), ("10:00", "11:00"))
    slots = []
    for eq_id in (SYN_BUS["equipment_1"], SYN_BUS["equipment_2"], SYN_BUS["equipment_3"]):
        for d in dates:
            for start, end in windows:
                slots.append(build_time_slot(eq_id, d, start, end, capacity=1))
    session.add_all(slots)


def synthetic_contexts() -> dict:
    """便捷构造器：返回合成 TrustedContext 的工厂函数字典（非 DB 写入）。

    使用 server-side identity，绝不从调用方 payload 构造身份。
    """
    from src.contracts import TrustedContext
    return {
        "student_a": lambda: TrustedContext.from_session(
            SYN_BUS["student_a"], "student", SYN_BUS["tenant"], [SYN_BUS["class_1"]],
            "TRC-SYN-BUS-A", "REQ-SYN-BUS-A"),
        "student_b": lambda: TrustedContext.from_session(
            SYN_BUS["student_b"], "student", SYN_BUS["tenant"], [SYN_BUS["class_2"]],
            "TRC-SYN-BUS-B", "REQ-SYN-BUS-B"),
        "student_a_wrong_scope": lambda: TrustedContext.from_session(
            SYN_BUS["student_a"], "student", SYN_BUS["tenant"], [SYN_BUS["class_2"]],
            "TRC-SYN-BUS-A2", "REQ-SYN-BUS-A2"),
        "teacher_c1": lambda: TrustedContext.from_session(
            SYN_BUS["teacher"], "teacher", SYN_BUS["tenant"], [SYN_BUS["class_1"]],
            "TRC-SYN-BUS-T1", "REQ-SYN-BUS-T1"),
        "teacher_wrong_scope": lambda: TrustedContext.from_session(
            SYN_BUS["teacher"], "teacher", SYN_BUS["tenant"], [SYN_BUS["class_2"]],
            "TRC-SYN-BUS-T2", "REQ-SYN-BUS-T2"),
    }