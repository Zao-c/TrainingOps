"""业务域服务（模块 5）/ Business-domain bounded contexts.

业务问题 business problem:
  在 AI 实训教学平台核心域（CourseProject -> Lesson -> PublishedLessonTask ->
  TrainingRun）之外，以独立 bounded context 提供三类辅助业务能力：
    (A) 教师反馈与核验  service.py   VerificationService
    (B) 异常报告        anomaly.py   AnomalyService + classify_from_features
    (C) 预约/审批/报修  booking.py   BookingService
  三者共享本包独占的一个 DeclarativeBase 与一个 SQLite DB，绝不复用
  src.persistence 的 Base，也不建立跨库外键。

数据后端可选 SQLite 或真实 PostgreSQL（由 V2_PG_* 决定）；全部走 SQLAlchemy 事务。
  多模态理解默认由 classify_from_features 的可解释规则完成；当上层注入真实视觉模型
  （src/vision）时，模型只负责报告"看到什么"，类别/严重度仍由服务端规则推导，
  且每次写入都必须学生本人确认 —— 任何模型都无权把设备标为已核验安全。
  所有数据 100% 合成，不读取真实教学素材。
"""
from .db import Base, make_engine, make_session_factory, init_db
from .models import (
    VerificationRecordRow, AuditVerificationRow,
    AnomalyReportRow, AnomalyAuditRow, AnomalyVerificationRow,
    EquipmentRow, BookingRow, RepairTicketRow, BookingAuditRow, TimeSlotRow,
    ResourceNodeRow,
)
from .resource_tree import (
    ResourceTreeService, ResourceNodeInput, ResourceBookingInput,
    overlap, hhmm_to_min, validate_interval, HOLDING_STATUSES, RESOURCE_KINDS,
)
from .seed import seed_business, synthetic_contexts, SYN_BUS, SYN
from .service import (
    VerifyDifficultyInput, VerificationService, WriteOutcome,
    now_iso, new_id, coerce, dumps, require_class, require_teacher,
    run_transaction, masked_trace_event,
)
from .anomaly import (
    AnomalyInput, VerifyAnomalyInput, AnomalyService, classify_from_features,
    classify_triple, CATEGORIES,
)
from .booking import (
    CreateBookingInput, RepairInput, LifecycleInput, BookingService,
    TRANSITIONS, ALL_HOLDING_STATUSES,
)
from .booking_slots import (
    TimeSlotService, build_time_slot, slot_is_available, OCCUPYING_STATUSES,
)

__all__ = [
    "Base", "make_engine", "make_session_factory", "init_db",
    "VerificationRecordRow", "AuditVerificationRow",
    "AnomalyReportRow", "AnomalyAuditRow", "AnomalyVerificationRow",
    "EquipmentRow", "BookingRow", "RepairTicketRow", "BookingAuditRow", "TimeSlotRow",
    "seed_business", "synthetic_contexts", "SYN_BUS", "SYN",
    "VerifyDifficultyInput", "VerificationService", "WriteOutcome",
    "now_iso", "new_id", "coerce", "dumps", "require_class", "require_teacher",
    "run_transaction", "masked_trace_event",
    "AnomalyInput", "VerifyAnomalyInput", "AnomalyService",
    "classify_from_features", "classify_triple", "CATEGORIES",
    "CreateBookingInput", "RepairInput", "LifecycleInput", "BookingService",
    "TRANSITIONS", "ALL_HOLDING_STATUSES",
    "TimeSlotService", "build_time_slot", "slot_is_available", "OCCUPYING_STATUSES",
    "ResourceNodeRow", "ResourceTreeService", "ResourceNodeInput",
    "ResourceBookingInput", "overlap", "hhmm_to_min", "validate_interval",
    "HOLDING_STATUSES", "RESOURCE_KINDS",
]