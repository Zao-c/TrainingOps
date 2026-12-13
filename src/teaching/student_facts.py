# -*- coding: utf-8 -*-
"""WP05：学生执行与教师核验的**四类事实并列读回**。

业务问题
--------
「学生做过」在教学场景里其实是四件不同的事，混在一起就会出错：

| # | 事实 | 谁产生的 | 能不能证明「学生真的练了」 |
|---|---|---|---|
| 1 | **预约资格** booking | 学生申请 + 教师审批 | 只能证明「有位置」，不能证明用过 |
| 2 | **设备实际使用** equipment_usage | 学生上机/释放 | 能证明「设备被开过」 |
| 3 | **学生提交** task_claim | 学生提交自报结果 | 只能证明「学生说做完了」 |
| 4 | **教师核验** task_review | 教师显式核验 | 唯一能证明「教师确认过」 |

这四类事实各有独立的表与独立的写入入口。把它们合并成一个「状态」字段，
会出现「学生自报 = 教师核验」这种致命混淆——本项目第一条不可妥协的规则
就是 student_reported 永远不等于 teacher_verified。

因此本模块只做**并列读回**：一次调用拿到四份事实，各自带来源与证据。

为什么需要「设备实际使用」这张表
------------------------------
现有 bookings.status 走出 pending -> approved -> in_use -> completed -> released，
看起来已经能表达「用过」。但它回答不了两个问题：
  * 这次使用属于哪次**训练运行**（同一学生同一天可能约两次）；
  * 使用发生在**预约之外**时（教师直接开放实验室练习），怎么记录。
所以单独记一条 usage 行，用 booking_id 与 training_run_id 双向可查，
并允许 booking 为空（有训练运行但没走预约）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from src.business.models import BookingOriginRow, BookingRow, EquipmentRow
from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical, expand_scope
from src.persistence.models import PlanPublishReceiptRow, TaskClaimRow

#: 设备使用记录的来源标记（可审查，不猜测）。
USAGE_SOURCE_BOOKING = "booking_start"
USAGE_SOURCE_MANUAL = "manual_open_lab"


class StudentFactsService:
    """把四类事实并列读回。**只读**为主：仅 record_usage / close_usage 会写。"""

    def __init__(self, core_session_factory, business_session_factory,
                 usage_session_factory=None) -> None:
        self.core = core_session_factory
        self.business = business_session_factory
        #: 使用记录默认与业务库同源（同一套 SQLite 文件 / 同一 PG 实例）。
        self.usage = usage_session_factory or business_session_factory

    # ------------------------------------------------------------------
    def collect(self, ctx: TrustedContext, task_version_id: str,
                training_run_id: str = "",
                booking_id: str = "",
                student_user_id: str = "") -> Dict[str, Any]:
        """以已授权的领取或预约为依据，读回同一次训练的事实。"""
        claim, bookings = self._resolve_scope(
            ctx, task_version_id, training_run_id, booking_id, student_user_id)
        run_id = claim.training_run_id if claim else ""
        booking = bookings[0] if len(bookings) == 1 else None
        facts = {
            "booking": self._booking_fact(booking),
            "equipment_usage": self._usage_fact(
                run_id, claim.class_id if claim else "", bookings,
                include_unbooked=not booking_id),
            "student_submission": self._submission_fact(claim),
            "teacher_review": self._review_fact(
                ctx, task_version_id, claim_id=claim.claim_id if claim else ""),
        }
        missing = [name for name, value in facts.items() if value is None]
        return {
            "task_version_id": task_version_id,
            "training_run_id": run_id,
            "booking_id": booking.booking_id if booking else "",
            "subject": "teacher_read" if ctx.is_teacher() else "self",
            "facts": facts,
            "missing": missing,
            "complete": not missing,
            "note": "四类事实各自独立；student_reported 不等于 teacher_verified。",
        }

    def _resolve_scope(self, ctx: TrustedContext, task_version_id: str,
                       training_run_id: str, booking_id: str,
                       student_user_id: str) -> tuple[Optional[TaskClaimRow], List[BookingRow]]:
        scope = expand_scope(ctx.class_scope_ids)
        booking = None
        if booking_id:
            with self.business() as s:
                booking = s.execute(select(BookingRow).where(
                    BookingRow.booking_id == booking_id,
                    BookingRow.class_id.in_(scope),
                )).scalar_one_or_none()
            if booking is None:
                raise ContractError(FailCode.FAIL_AUTHZ, "booking is outside the authorized scope",
                                    detail={"reason_code": "booking_scope_mismatch"})

        subject = ctx.user_id
        if ctx.is_teacher():
            subject = student_user_id or (booking.student_user_id if booking else "")
            if not subject:
                raise ContractError(FailCode.FAIL_SCHEMA, "teacher must select a student or booking",
                                    detail={"reason_code": "subject_required"})

        with self.core() as s:
            claim = s.execute(select(TaskClaimRow).where(
                TaskClaimRow.user_id == subject,
                TaskClaimRow.tenant_id == ctx.tenant_id,
                TaskClaimRow.class_id.in_(scope),
                TaskClaimRow.task_version_id == task_version_id,
            )).scalar_one_or_none()

        run_id = claim.training_run_id if claim else ""
        if training_run_id and training_run_id != run_id:
            raise ContractError(FailCode.FAIL_AUTHZ, "training run does not match an authorized claim",
                                detail={"reason_code": "training_scope_mismatch"})
        if booking:
            if not self._booking_matches(booking, claim, subject, task_version_id):
                raise ContractError(FailCode.FAIL_AUTHZ, "booking does not match the authorized subject and task",
                                    detail={"reason_code": "booking_scope_mismatch"})
            return claim, [booking]
        if not run_id:
            return claim, []
        with self.business() as s:
            candidates = s.execute(select(BookingRow).where(
                BookingRow.training_run_id == run_id,
                BookingRow.class_id.in_(expand_scope([claim.class_id])),
            ).order_by(BookingRow.id)).scalars().all()
        return claim, [
            row for row in candidates
            if self._booking_matches(row, claim, subject, task_version_id)
        ]

    def active_booking_context(self, ctx, task_version_id, training_run_id, resource_tree):
        """Read the current run's authorized reservation and its resource labels."""
        _, bookings = self._resolve_scope(ctx, task_version_id, training_run_id, "", "")
        active = [row for row in bookings if row.status == "in_use"]
        active = active or [row for row in bookings if row.status == "approved"]
        if len(active) != 1:
            return {}
        booking = active[0]
        resource_id = booking.resource_id or booking.equipment_id
        nodes = {node["node_id"]: node for node in resource_tree.list_nodes(ctx, booking.class_id)}
        node = nodes.get(resource_id, {})
        station_id = node.get("parent_id") if node.get("kind") == "equipment" else resource_id
        station = nodes.get(station_id, {})
        equipment = [item for item in nodes.values() if item["kind"] == "equipment"
                     and (item["node_id"] == booking.equipment_id
                          or (not booking.equipment_id and item["parent_id"] == station_id))]
        equipment_name = equipment[0].get("name") if len(equipment) == 1 else None
        if booking.equipment_id and not equipment_name:
            with self.business() as session:
                equipment_name = session.scalar(select(EquipmentRow.name).where(
                    EquipmentRow.equipment_id == booking.equipment_id,
                    EquipmentRow.class_id.in_(expand_scope([booking.class_id])),
                ))
        return {"workstation": station.get("name") or station_id or resource_id or None,
                "equipment_name": equipment_name}

    def _booking_matches(self, booking: BookingRow, claim: Optional[TaskClaimRow], subject: str,
                         task_version_id: str) -> bool:
        run_id = claim.training_run_id if claim else ""
        if claim and canonical(booking.class_id) != canonical(claim.class_id):
            return False
        if booking.task_version_id and booking.task_version_id != task_version_id:
            return False
        if booking.student_user_id == subject:
            if run_id and booking.training_run_id:
                return booking.training_run_id == run_id
            if booking.task_version_id:
                return True
        elif not run_id or booking.training_run_id != run_id:
            return False

        # 班级预约由教师持有。领取、实训运行与已提交的发布回执同时吻合才可关联。
        with self.business() as s:
            origin = s.execute(select(BookingOriginRow).where(
                BookingOriginRow.booking_id == booking.booking_id,
                BookingOriginRow.class_id.in_(expand_scope([booking.class_id])),
            )).scalar_one_or_none()
        if origin is None:
            return False
        with self.core() as s:
            receipt = s.execute(select(PlanPublishReceiptRow.booking_ids_json).where(
                PlanPublishReceiptRow.operation_id == origin.operation_id,
                PlanPublishReceiptRow.revision_id == origin.revision_id,
                PlanPublishReceiptRow.class_id.in_(expand_scope([booking.class_id])),
                PlanPublishReceiptRow.published_task_version_id == task_version_id,
                PlanPublishReceiptRow.status == "committed",
            )).scalar_one_or_none()
        try:
            booking_ids = json.loads(receipt or "[]")
        except ValueError:
            return False
        return isinstance(booking_ids, list) and booking.booking_id in booking_ids

    @staticmethod
    def _booking_fact(booking: Optional[BookingRow]):
        if booking is None:
            return None
        return {
            "source": "bookings",
            "booking_id": booking.booking_id,
            "status": booking.status,
            "resource_id": booking.resource_id or booking.equipment_id,
            "booking_date": booking.booking_date,
            "interval": [booking.start_min, booking.end_min],
            "approved": booking.status in ("approved", "in_use", "completed"),
            "note": "预约只证明有位置；是否真的用过看 equipment_usage。",
        }

    # ---- 2) 设备实际使用 ----
    def _usage_fact(self, training_run_id: str, class_id: str, bookings: List[BookingRow],
                    *, include_unbooked: bool):
        if not training_run_id or not class_id:
            return None
        booking_ids = [booking.booking_id for booking in bookings]
        if include_unbooked:
            booking_ids.append("")
        rows = self.list_usage(self.usage, training_run_id,
                               allowed_class_ids=[class_id],
                               verified_booking_ids=booking_ids)
        if not rows:
            return None
        return {
            "source": "equipment_usage",
            "count": len(rows),
            "records": rows,
            "note": "由 start/release 或手工开放实验室产生，独立于预约状态。",
        }

    @staticmethod
    def list_usage(session_factory, training_run_id: str = "",
                   booking_id: str = "",
                   allowed_class_ids: Optional[List[str]] = None,
                   verified_booking_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """按已知训练或预约键读取使用记录，兼容尚未迁移的旧库。"""
        from src.business.models import EquipmentUsageRow
        if not training_run_id and not booking_id:
            return []
        try:
            with session_factory() as s:
                q = select(EquipmentUsageRow)
                if training_run_id:
                    q = q.where(EquipmentUsageRow.training_run_id == training_run_id)
                if booking_id:
                    q = q.where(EquipmentUsageRow.booking_id == booking_id)
                if allowed_class_ids is not None:
                    q = q.where(EquipmentUsageRow.class_id.in_(expand_scope(allowed_class_ids)))
                if verified_booking_ids is not None:
                    q = q.where(EquipmentUsageRow.booking_id.in_(verified_booking_ids))
                rows = s.execute(q.order_by(EquipmentUsageRow.id)).scalars().all()
        except Exception:
            return []
        return [{
            "usage_id": r.usage_id,
            "booking_id": r.booking_id,
            "training_run_id": r.training_run_id,
            "resource_id": r.resource_id,
            "source": r.source,
            "started_at": r.started_at,
            "ended_at": r.ended_at,
            "status": r.status,
        } for r in rows]

    # ---- 3) 学生提交（student_reported）----
    @staticmethod
    def _submission_fact(row: Optional[TaskClaimRow]):
        if row is None:
            return None
        return {
            "source": "task_claims",
            "claim_id": row.claim_id,
            "training_run_id": row.training_run_id,
            "status": row.status,
            "claimed_at": row.claimed_at,
            "submitted_at": row.submitted_at or "",
            "reported_by": "student",
            "is_teacher_verified": False,
            "note": "学生自报。status=submitted 也只代表学生说做完了。",
        }

    # ---- 4) 教师核验（teacher_verified）----
    def _review_fact(self, ctx: TrustedContext, task_version_id: str,
                     claim_id: str = ""):
        """教师核验事实。**必须**绑定到本次领取（claim_id）。

        为什么不能按「版本 + 班级」取最新一条：同一班多个学生用同一版本，
        取最新会读到别人的核验结论，等于把「同学被核验了」当成「我被核验了」。
        没有 claim_id 时只统计数量，不宣称某条是「我的」。
        """
        from src.persistence.models import TaskReviewRow
        # 验收缺陷：没有匹配领取时曾回落到「按版本 + 班级取一条」，
        # 于是读到同班别人的核验结论。现在**没有 claim_id 就不查询**——
        # 没有领取就谈不上「我的核验」，返回缺项而不是猜一条。
        if not claim_id:
            return None
        scope = expand_scope(ctx.class_scope_ids)
        if not scope:
            return None
        with self.core() as s:
            q = select(TaskReviewRow).where(
                TaskReviewRow.task_version_id == task_version_id,
                TaskReviewRow.claim_id == claim_id,
                TaskReviewRow.class_id.in_(scope)).order_by(TaskReviewRow.id)
            rows = s.execute(q).scalars().all()
        if not rows:
            return None
        latest = rows[-1]
        return {
            "source": "task_review_records",
            "count": len(rows),
            "review_id": latest.review_id,
            "claim_id": latest.claim_id,
            "verdict": latest.verdict,
            "reviewed_by_hash": latest.reviewer_hash,
            "created_at": latest.created_at,
            "is_teacher_verified": latest.verdict == "verified",
            "note": "教师显式核验，写独立表；不改学生自报状态。",
        }

    # ------------------------------------------------------------------
    def record_usage(self, ctx: TrustedContext, *,
                     resource_id: str,
                     training_run_id: str = "",
                     booking_id: str = "",
                     source: str = USAGE_SOURCE_MANUAL,
                     operation_id: str = "") -> Dict[str, Any]:
        """记一条设备实际使用。**幂等**：同 operation_id 只落一行。

        为什么单独记而不是改 booking.status：
          预约状态表达「这个位置被订了」，使用记录表达「这台设备被开了」。
          教师手工开放实验室时根本没有预约，却确实产生了使用事实。
        """
        from src.business.models import EquipmentUsageRow
        from src.shared.ids import new_business_id
        from src.shared.timeutil import now_iso_utc

        op = (operation_id or "").strip() or new_business_id("OP-USE-")
        scope = [canonical(c) for c in ctx.class_scope_ids or ()]
        if not scope:
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "no class scope on this identity")
        with self.business() as s:
            existing = s.execute(select(EquipmentUsageRow).where(
                EquipmentUsageRow.operation_id == op)).scalars().first()
            if existing is not None:
                return {"usage_id": existing.usage_id, "created": False,
                        "operation_id": op}
            row = EquipmentUsageRow(
                usage_id=new_business_id("USE-"), operation_id=op,
                booking_id=booking_id, training_run_id=training_run_id,
                resource_id=resource_id, source=source,
                started_at=now_iso_utc(), ended_at="", status="in_use",
                class_id=scope[0])
            s.add(row)
            s.commit()
            return {"usage_id": row.usage_id, "created": True, "operation_id": op}

    def close_usage(self, ctx: TrustedContext, usage_id: str) -> Dict[str, Any]:
        """结束一条使用记录。**只做权限与生命周期校验**，不做状态猜测。

        验收缺陷：此前只校验班级，于是同班任何学生都能结束别人的使用。

        现在的规则（与预约释放对齐）：
          * 角色：学生只能结束**自己权限内**的记录；教师可结束本班记录；
          * 归属：学生必须能对该记录对应的预约/训练负责；
          * 生命周期：只允许 in_use -> released；已结束的幂等返回，不改证据。

        **优先路径仍是预约的 release 动作**（`BookingService.release_equipment`），
        它在同一事务里闭合使用记录。本方法只作为保留的独立入口，
        因此必须把同样的约束补齐。
        """
        from src.business.models import EquipmentUsageRow
        from src.shared.timeutil import now_iso_utc
        with self.business() as s:
            row = s.execute(select(EquipmentUsageRow).where(
                EquipmentUsageRow.usage_id == usage_id)).scalars().first()
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown usage_id: " + str(usage_id))
            scope = [canonical(c) for c in ctx.class_scope_ids or ()]
            if canonical(row.class_id) not in scope:
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "usage record belongs to another class")
            # ---- 角色与归属 ----
            if not self._may_close_usage(ctx, row, s):
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "only the owning student or a class teacher may close this usage",
                    detail={"reason_code": "usage_not_owned",
                            "usage_id": row.usage_id})
            # ---- 生命周期：只允许 in_use -> released ----
            if row.status not in ("in_use", "released"):
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "usage is not in a closable state: " + str(row.status),
                    detail={"reason_code": "usage_illegal_transition",
                            "current_status": row.status})
            if not row.ended_at:
                row.ended_at = now_iso_utc()
                row.status = "released"
                s.commit()
            return {"usage_id": row.usage_id, "status": row.status,
                    "ended_at": row.ended_at, "idempotent": True}

    def _may_close_usage(self, ctx: TrustedContext, usage, s) -> bool:
        """谁能结束这条使用记录。**先看角色，再看归属**。

        学生：使用记录必须对应**本人的**预约（booking.student_user_id）。
        若使用记录没有预约（教师手工开放），学生无权结束——那不是他的占用。
        教师：只要求在本班作用域内（上面已校验 class）。
        """
        if getattr(ctx, "is_teacher", lambda: False)():
            return True
        booking_id = str(usage.booking_id or "")
        if not booking_id:
            return False
        from src.business.models import BookingRow
        owner = s.execute(select(BookingRow).where(
            BookingRow.booking_id == booking_id)).scalars().first()
        if owner is None:
            return False
        return str(owner.student_user_id) == str(ctx.user_id)

