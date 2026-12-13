"""业务域表结构 / ORM rows for the three auxiliary bounded contexts.

业务问题 business problem:
  (A) 教师核验、 (B) 异常报告、 (C) 预约/审批/设备/报修 需要各自的事务边界。
  UNIQUE(operation_id) 只加在业务主表上；审计表 (Audit*Row) 与主表同事务写入，
  但绝不加 UNIQUE(operation_id)（G13：一次业务操作只承认一条主记录，审计可多条）。

LOCAL SUBSTITUTE: SQLAlchemy + SQLite 内存/文件库；不是 PostgreSQL 生产 E2E。
  跨域引用 (record_id / training_run_id / reporter_run_id) 全部为纯字符串镜像，
  绝不建立跨库外键，也绝不 import src.persistence。
"""
from sqlalchemy import String, Text, Integer, Float, Index, text
from sqlalchemy.orm import Mapped, mapped_column
from .db import Base


# ---------------- (A) 教师反馈与核验 / teacher verification ----------------
class VerificationRecordRow(Base):
    """一条教师显式核验动作。学生自述的 difficulty record 只在 Agent 库中存在，
    这里用 record_id 字符串镜像引用（NOT a cross-DB FK）。"""
    __tablename__ = "verification_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    verification_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    record_id: Mapped[str] = mapped_column(String(64), nullable=False)
    training_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    teacher_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_verification_class", "class_id"),
                      Index("ix_verification_record", "record_id"),)


class AuditVerificationRow(Base):
    """与 VerificationRecordRow 同一事务；不设 UNIQUE(operation_id)。"""
    __tablename__ = "audit_verifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_hash: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_audit_verification_op", "operation_id"),)


# ---------------- (B) 异常报告 / anomaly report ----------------
class AnomalyReportRow(Base):
    """status 恒为 "student_reported"（F09）；verification_status 只能由
    AnomalyService.verify_anomaly 的显式教师动作改写，绝不自动升级。"""
    __tablename__ = "anomaly_reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    reporter_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reporter_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    image_ref: Mapped[str] = mapped_column(String(128), default="")
    extracted_features_json: Mapped[str] = mapped_column(Text, default="{}")
    suggested_category: Mapped[str] = mapped_column(String(32), default="")
    suggested_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    suggested_reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="student_reported")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_anomaly_class", "class_id"),)


class AnomalyVerificationRow(Base):
    """异常核验（与 (A) 平行）：verify_anomaly 显式教师动作产生。
    AnomalyReportRow.status 恒为 student_reported，绝不因本表而自动升级。"""
    __tablename__ = "anomaly_verifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    verification_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    report_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    teacher_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_anomaly_verification_class", "class_id"),)


class AnomalyAuditRow(Base):
    """异常域审计；与主表/状态变更同事务；不设 UNIQUE(operation_id)。"""
    __tablename__ = "audit_anomalies"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_hash: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_audit_anomaly_op", "operation_id"),)


# ---------------- (C) 预约/审批/设备/报修 ----------------
class EquipmentRow(Base):
    __tablename__ = "equipment"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    equipment_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="available")


class BookingRow(Base):
    __tablename__ = "bookings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    booking_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    student_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    equipment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    time_slot: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    approver_user_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    # V2-CORE-BUSINESS-REBASE: 纯字符串镜像，引用核心域 PublishedLessonTask /
    # TrainingRun 的 ID。不建跨库外键、不 import src.persistence。默认空串，
    # 既有 C1~C7 不传这两个字段也能通过（向后兼容）。
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    training_run_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # 生命周期时间戳（可空；旧行/旧测试不受影响）。
    started_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    finished_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    released_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    cancelled_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    # WP02：半开区间 [start_min, end_min) 的分钟数（当天 0~1440）。0/0 表示该行
    # 未登记区间——历史行与未传区间的新行都落在这里，冲突判定据此退回
    # 「equipment_id + time_slot 精确相等」的旧口径，不改变历史语义。
    # 不直接用 time_slot 字符串比较：字符串既不能表达重叠，也不能表达相邻
    # （09:00 结束 vs 09:00 开始应互不冲突）。
    start_min: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    end_min: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 被预约的资源节点 ID（room/workstation/equipment）。空串=旧行，仅按 equipment_id 判定。
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # TA-16：预约发生的日期（YYYY-MM-DD）。区间冲突必须连同日期一起比较，否则
    # 「明天同一时刻」会被当成冲突（TA-15 的 P1）。空串=旧行，不参与区间判定。
    booking_date: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    # V2-CORE-BUSINESS-REBASE / 并发根治（Lead 实证 8 线程曾写入 3 条）：
    # 数据库级「部分唯一索引」保证同一 equipment_id + time_slot 在占用状态下
    # 最多一行。SQLite 与 PostgreSQL 都支持 WHERE 部分索引；released/cancelled/
    # rejected 不在 WHERE 里，因此同一时段释放后可再次预约（R4/R5）。
    # 应用层 SELECT 只做前置快速失败，真正的互斥由本索引 + IntegrityError 兜底。
    __table_args__ = (
        Index("ix_booking_class", "class_id"),
        Index("ix_booking_slot", "equipment_id", "time_slot"),
        Index("ix_booking_status", "status"),
        Index("ix_booking_resource", "resource_id", "start_min"),
        # TA-16：占用键从 equipment_id 改为「设备或资源」。
        # 工位/房间预约的 equipment_id 为空串，旧索引会把两个不同的工位当成同一个键
        # ('', time_slot)，导致第二笔预约撞唯一约束并返回 FAIL_DB（TA-15 的 P1）。
        # 用表达式索引后：设备行按 equipment_id 互斥（旧语义不变），
        # 非设备行按 resource_id 互斥（不同工位可并行，同一工位仍排他）。
        #
        # TA-20 有意**不改动**这条索引。曾尝试把键物化成 hold_key/hold_date 两列再
        # 建三列索引，回退的原因是：物化列对**不写该列**的写入方（历史脚本、
        # 滚动升级中的旧代码、直接 SQL 造数）一律留空串，于是两条毫不相干的预约
        # 会共用 ('', '', time_slot) 这个键而互相撞唯一约束——TA-17/TA-18 的造数
        # 用例当即复现。表达式索引则对任何写入方都算出正确的键。
        # 区间重叠与「整室 vs 其下工位」本来也不是本索引能表达的（09:00-10:00 与
        # 09:30-10:30 的键不同），那由 occupancy.py 的互斥锁 + resource_tree 的
        # 区间判定负责；本索引只做「同资源同刻同串」的最后一道网。
        Index("uq_booking_hold",
              text("(CASE WHEN equipment_id = '' THEN resource_id ELSE equipment_id END)"),
              "time_slot", unique=True,
              sqlite_where=text("status IN ('pending','approved','in_use','completed')"),
              postgresql_where=text("status IN ('pending','approved','in_use','completed')")),
    )


class RepairTicketRow(Base):
    __tablename__ = "repair_tickets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    equipment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reporter_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)


class TimeSlotRow(Base):
    """V2-CORE-BUSINESS-REBASE：真实「时段资源模型」（100% 合成）。

    一台模拟设备在某个日期可有多个可预约时段；capacity 为合成容量（本项目
    固定 1 = 同一设备同一时段排他）。status ∈ {"open","blocked"}：
      open    -> 可被查询/预约；
      blocked -> 合成检修占用（教师显式动作设置），查询可用时段时不返回。
    设备本身 in_repair 时，其全部时段都视为不可用（不依赖本表状态）。
    slot_id 形如 "SLOT-EQ-SYN-BUS-001-2026-11-09-0800"，完全由合成种子生成。

    人机安全边界：本表只描述**模拟/合成设备**的时段，绝不驱动真实硬件。
    """
    __tablename__ = "time_slots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slot_id: Mapped[str] = mapped_column(String(96), unique=True, nullable=False)
    equipment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    date: Mapped[str] = mapped_column(String(16), nullable=False)
    start: Mapped[str] = mapped_column(String(8), nullable=False)
    end: Mapped[str] = mapped_column(String(8), nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    __table_args__ = (Index("ix_slot_equipment_date", "equipment_id", "date"),)


class EquipmentUsageRow(Base):
    """设备**实际使用**记录（WP05）。与预约状态是两件事。

    业务问题：
      `bookings.status` 表达「这个位置被订了」，回答不了两个问题：
        ① 这次使用属于哪一次训练运行（同学生同一天可能约两次）；
        ② 教师直接开放实验室练习时根本没有预约，却确实产生了使用事实。
      把「使用」塞进预约状态，会让「有预约」看起来等于「真的练过」——
      而这正是学生自报与教师核验之外最容易混的一类事实。

    建模：
      * booking_id 可为空（无预约的使用）；
      * training_run_id 可为空（还没领取任务就上机）；
      * operation_id UNIQUE：重试不会落第二条使用记录；
      * status 只表达占用/结束，不表达教学结论。
    """
    __tablename__ = "equipment_usage"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    usage_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    booking_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    training_run_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: booking_start | manual_open_lab
    source: Mapped[str] = mapped_column(String(32), nullable=False,
                                        default="manual_open_lab")
    started_at: Mapped[str] = mapped_column(String(32), nullable=False)
    ended_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    #: in_use | released
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="in_use")
    __table_args__ = (
        Index("ix_usage_run", "training_run_id"),
        Index("ix_usage_booking", "booking_id"),
        Index("ix_usage_class", "class_id"),
    )


class BookingAuditRow(Base):
    """预约/设备域审计；无 UNIQUE(operation_id)，actor_hash 恒为哈希而非明文 user_id。"""
    __tablename__ = "audit_bookings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_hash: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_audit_booking_op", "operation_id"),)


# ---------------- (D) 资源树：房间 → 工位 → 设备 ----------------
class ResourceNodeRow(Base):
    """WP02 资源树节点；只描述合成/模拟教学资源，绝不读取真实设备台账。

    业务问题 business problem：
      C1~C7 的预约只认「设备 + 时段」，设备是平铺的。真实教学现场是
      「整室 → 工位 → 设备」三层：占用整室意味着其中每个工位与设备都不可再约，
      反过来占了一台设备，其父工位和父房间也随之中断。平铺模型无法表达这件事，
      于是出现了「整室已排课、里面的机械臂还能被单独约走」的错配。

    建模选择（与既有 equipment 表的关系）：
      * 设备沿用既有 equipment 行（不复制、不改主键），本表只新增 room/workstation
        两类节点，并用 parent_id 把节点挂成树；设备通过 equipment_parent_id 挂到工位；
      * parent_id + kind 构成任意深度的树，但本轮只用三层；更深的层级不禁止，
        也不在验收范围内；
      * class_id 沿用业务域班级口径（C1-SYN/C2-SYN），跨班越界一律 FAIL_AUTHZ。

    区间冲突不落在本表，落在 bookings 的 start_min/end_min（见 BookingRow）。
    """
    __tablename__ = "resource_nodes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # room|workstation
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 父节点 node_id；房间为空串（根节点）。空串而非 NULL，是为了让遍历与唯一约束
    #: 在 SQLite 与 PostgreSQL 上行为一致（NULL 在唯一索引里互不相等）。
    parent_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: 节点自身状态：available | in_repair（房间/工位维护中时其下整枝不可约）。
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="available")
    #: 既有 equipment 行挂到本工位时写这里；历史 equipment 行无需回填。
    equipment_parent_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    __table_args__ = (
        Index("ix_resource_node_parent", "parent_id"),
        Index("ix_resource_node_class", "class_id", "kind"),
        Index("ix_resource_node_equipment", "equipment_parent_id"),
    )

# ---------------------------------------------------------------------------
# WP03-A（TA-37）：预约归属登记
#
# 为什么必须由服务端单独记一张表
#   TA-36 的验收用真实 HTTP 走完了完整业务链：学生先约了工位，教师发布同一
#   时段的方案时收到 resource_conflict，随后取消方案并补偿，系统却把学生
#   原有的预约取消了。根因是归属判据取自**请求方可控的值**：
#     * 旧格式按 purpose 文本找标记 —— purpose 是普通预约的自由文本字段；
#     * 新格式按 operation_id 子键读回 —— 普通预约入口同样接受这种键。
#   请求方能写的东西，永远不能充当归属证明。
#
#   本表由协调层在**创建预约的同一事务**里写入，只记录"哪次发布创建了哪笔
#   预约"。它与 bookings 是同一个业务库，因此写入原子；普通预约入口根本不
#   知道这张表的存在，也就无法伪造。
#
# UNIQUE(booking_id) 是物理防线：一笔预约只能有一个归属来源。
# ---------------------------------------------------------------------------
class BookingOriginRow(Base):
    """预约的来源登记：哪一次发布的哪一条占用创建了它。"""
    __tablename__ = "booking_origins"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 被创建的那笔预约（一预约一来源）。
    booking_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: 发布操作键；与核心域的回执 operation_id 对应（字符串镜像，非跨库外键）。
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 方案修订 ID，用于区分同一发布下的不同修订。
    revision_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                             server_default=text("''"))
    #: 该预约对应修订里的第几条占用（0 基）。重试时据此核对同一占用。
    hold_index: Mapped[int] = mapped_column(Integer, nullable=False,
                                            server_default=text('0'))
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        Index("ix_booking_origin_op", "operation_id"),
        Index("ix_booking_origin_rev", "revision_id"),
    )
