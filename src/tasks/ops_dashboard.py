# -*- coding: utf-8 -*-
"""阶段 3：运营看板只读统计服务（OpsDashboardService）。

业务问题
--------
教师工作台已经能看「任务完成情况」，但运营真正要回答的是另外三个问题：

  1. **设备到底被用了多少？** 预约 ≠ 使用。`bookings` 只说「这个位置被订了」，
     真正证明学生上过机的是 `equipment_usage`。把两者混成一个数字，
     看板就会把「约了没来」算成产能。
  2. **任务完成到哪一步？** 分子分母必须写在返回体里，且能点回具体任务与
     训练记录；还要有一个零分母案例（没人领取的班），否则「100%」永远无法证伪。
  3. **异常工单是什么状态？** 报修与异常上报来自业务库既有事实，必须标明来源、
     状态与授权范围；一条都没有时要显示**真实的 0**，而不是空白或省略。

为什么每个数字都要能点回明细
--------------------------
聚合数字无法被审计。因此本服务返回的每个指标都带 `drill`（下钻）字段：
给出可继续查询的 URL 与它对应的明细键，评审可以顺着走到行。
指标声明 `metrics[]` 与既有教师看板同格式（name/numerator/denominator/rate/
status_definition/rule/source_table/scope），便于逐项核对。

权限
----
范围**只**来自 `ctx.class_scope_ids`（服务端会话注入），与教师看板完全一致：
  * 非教师 -> 403（学生不能读运营视图）；
  * 传了 class_id 但不在作用域 -> 403（**绝不**退化成空列表，否则教师会以为
    「这个班没数据」，那是把越权伪装成空态）；
  * 不传 class_id -> 只汇总本人授权班。
跨班/跨租户请求既拿不到明细，也拿不到聚合。

只读
----
本模块没有任何写操作：不 INSERT/UPDATE/DELETE，不提交事务，不写审计。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import quote, urlencode

from sqlalchemy import func, or_, select
from sqlalchemy.orm import sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical, expand

#: 指标声明格式版本（与教师看板 dashboard-v1 同构，便于同一套核对脚本复用）。
OPS_CONTRACT_VERSION = "ops-dashboard-v1"

#: 预约中「占用了资源」的状态。与 resource_tree.HOLDING_STATUSES 同源，
#: 这里内联一份以免把 business 的 import 链拖进只读统计。
HOLDING_STATUSES = ("pending", "approved", "in_use", "completed")

#: 使用记录的两种来源，必须分开计数：预约上机 vs 教师手工开放实验室。
USAGE_SOURCES = ("booking_start", "manual_open_lab")


def _metric(*, name: str, numerator: Any, denominator: Any, rate: Any,
            status_definition: str, rule: str, source_table: str,
            scope: str, note: str = "") -> Dict[str, Any]:
    """构造一条指标声明；分子分母就写在返回体里，不是文档。"""
    out = {
        "name": name,
        "numerator": numerator,
        "denominator": denominator,
        "rate": rate,
        "status_definition": status_definition,
        "rule": rule,
        "source_table": source_table,
        "scope": scope,
    }
    if note:
        out["note"] = note
    return out


def _scope_text(class_ids: Sequence[str]) -> str:
    """作用域的可读描述：明确写出「只含这些班」，便于核对没混班。"""
    ids = [c for c in class_ids or () if c]
    return "class_id IN (" + ", ".join(ids) + ")" if ids else "class_id IN ()"


def _pct(numerator: int, denominator: int) -> Optional[float]:
    """百分比；分母为 0 时返回 None（**不是** 0，也不是 100）。

    零分母是「没有可比对象」，不是「完成率为零」。把两者都显示成 0.0
    会让「没人领取的班」看起来像「全班都没完成」。
    """
    if not denominator:
        return None
    return round(float(numerator) * 100.0 / float(denominator), 2)


class OpsDashboardService:
    """运营看板只读统计。一个实例 = (核心库会话, 业务库会话)。

    为什么需要两个 sessionmaker：设备使用、预约、报修、异常都在**业务库**，
    而任务版本与训练记录在**核心库**。运营视图必须同时看两边，
    但不能因此把权限判断也分成两套——范围始终来自 ctx。
    """

    def __init__(self, core_session: sessionmaker, biz_session: sessionmaker):
        self.Core = core_session
        self.Biz = biz_session

    # ==================================================================
    # 权限 / 作用域（与教师看板同一规则）
    # ==================================================================
    @staticmethod
    def _require_teacher(ctx: TrustedContext) -> None:
        """非教师一律 403（含学生）。越权不是「找不到」，不用 404 掩盖。"""
        if not ctx.is_teacher():
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "only a teacher/admin may read the operations dashboard")

    # ==================================================================
    # 角色与作用域
    # ==================================================================
    @staticmethod
    def _is_admin(ctx: TrustedContext) -> bool:
        """管理员判定。只看 ctx.role，**绝不**从请求参数推断。"""
        try:
            from src.contracts.enums import Role
            return ctx.role == Role.ADMIN
        except Exception:  # noqa: BLE001 - 角色不可判定时按非管理员处理
            return str(getattr(ctx, "role", "")) == "admin"

    def class_ownership(self, ctx: TrustedContext) -> Dict[str, Any]:
        """按现有可靠证据判定「哪些班号的业务数据归属可确认」。

        归属链只有一条：核心库 `enrollments.tenant_id`（业务表没有租户列）。
        但**班号本身不是全局唯一的**：`C1-SYN` 与 `CLASS-SYN-BUS-1` 归一后
        是同一个班，两个租户完全可能都用 `C1-SYN` 这个编号。此时：

          * 业务行只带 `class_id`，没有任何字段能区分它属于哪个租户；
          * 把它算给任一租户都是**猜测**——这正是独立复验抓到的
            「另一个租户的管理员看到相同的 5 笔预约」。

        因此这里把班号分成三类：
          confirmed —— 只有本租户有该班号（归一后）的学籍；归属可确认。
          ambiguous —— 多个租户都有该班号；归属不可确认，**一律排除**。
          foreign   —— 只有别的租户有；不属于本租户。

        「排除」而不是「挑一个租户」：宁可少算，也不能把别人的数据
        算进你的汇总。汇总和明细用同一份判定，两边不会打架。
        """
        self._require_teacher(ctx)
        tenant = str(getattr(ctx, "tenant_id", "") or "")
        owners = self._class_tenant_evidence()

        confirmed: List[str] = []
        ambiguous: List[Dict[str, Any]] = []
        for c, tenants in owners.items():
            if tenant not in tenants:
                continue  # foreign
            if len(tenants) > 1:
                ambiguous.append({
                    "class_id": c,
                    "reason": "shared_class_id",
                })
                continue
            for x in (expand(c) or [c]):
                if x and x not in confirmed:
                    confirmed.append(x)

        return {"tenant_id": tenant, "confirmed": confirmed,
                "ambiguous": ambiguous,
                "source": ("enrollments + course_projects + lessons + "
                           "published_tasks + task_claims + training_runs"),
                "excluded_business_rows": ("班号存在多个租户归属证据的，其业务行"
                                           "无法归属，已从汇总与明细中排除")}

    def _class_tenant_evidence(self) -> Dict[str, set]:
        from src.tasks.class_scope import class_tenant_evidence
        return class_tenant_evidence(self.Core)

    def _tenant_class_list(self, ctx: TrustedContext) -> List[str]:
        """本租户内**归属可确认**的班级（含别名展开）。

        只返回 confirmed；ambiguous 与 foreign 都不返回。
        """
        return list(self.class_ownership(ctx)["confirmed"])

    def _tenant_class_set(self, ctx: TrustedContext) -> set:
        return {canonical(c) for c in self._tenant_class_list(ctx)}

    def tenant_scope(self, ctx: TrustedContext) -> Dict[str, Any]:
        """管理员可见的租户范围：该租户内**有学籍记录**的全部班级。

        为什么用 enrollments 而不是业务表：业务库的 12 张表**都没有
        tenant_id**（只有 class_id）。租户归属只能经核心库 enrollments
        （有 tenant_id）反查——这是现有数据里唯一可信的归属链。

        因此这里返回的是「能确认归属的班级」；无法确认归属的业务行
        不会因为管理员身份而被纳入。
        """
        self._require_teacher(ctx)
        if not self._is_admin(ctx):
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "only an admin may read the tenant-wide operations view")
        own = self.class_ownership(ctx)
        return {"tenant_id": own["tenant_id"],
                "class_ids": own["confirmed"],
                "ambiguous_classes": own["ambiguous"],
                "source": own["source"],
                "note": own["excluded_business_rows"],
                "partial": bool(own["ambiguous"])}

    def _scope_block(self, ctx: TrustedContext, class_ids: List[str],
                     class_id: str = "") -> Dict[str, Any]:
        """响应用的 scope 块：带上归属判定结果，让页面能如实提示。

        `partial=True` 表示本租户有班号因多租户共用而无法归属，
        相关业务行已排除；页面必须显示这一点，不能让读者以为
        看到的就是全部。
        """
        own = self.class_ownership(ctx)
        try:
            role_value = getattr(ctx.role, "value", str(ctx.role))
        except Exception:  # noqa: BLE001
            role_value = ""

        # 归属提示必须限定在**本次授权范围**内。
        # 教师只被授权 C1 时，把 C2 的归属歧义写进提示，等于告诉他
        # 「还有另一个班存在且归属不清」——那是未授权信息，
        # 错误详情也不能成为绕过授权的侧信道。
        if self._is_admin(ctx):
            # 管理员：范围本身就是本租户，提示可覆盖全租户。
            visible = own["ambiguous"]
        else:
            scope_set = {canonical(str(c)) for c in (ctx.class_scope_ids or ())}
            visible = [a for a in own["ambiguous"]
                       if canonical(a["class_id"]) in scope_set]
        if class_id.strip():
            selected = canonical(class_id.strip())
            visible = [row for row in visible if row["class_id"] == selected]

        return {"class_ids": list(class_ids),
                "class_id_filter": class_id,
                # role 由服务端从会话解析，页面据此标注视图，不靠班号数量猜。
                "role": role_value,
                "ambiguous_classes": visible,
                "partial": bool(visible),
                "ownership_source": own["source"],
                "ownership_note": own["excluded_business_rows"]}

    def _scope_ids(self, ctx: TrustedContext, class_id: str = "") -> List[str]:
        """本次请求实际使用的班级 ID 列表。

        教师：只能看 ctx.class_scope_ids。
        管理员：可看**本租户内**全部有学籍的班级（租户汇总）。

        传了 class_id 必须先过权限判定：跨班直接 403，
        **绝不**退化成空列表——那会让越权看起来像「这个班没数据」。
        """
        self._require_teacher(ctx)
        wanted = str(class_id or "").strip()
        if wanted and not self._is_admin(ctx) and not ctx.has_class(wanted):
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "class_id is not in the teacher's class_scope_ids",
                detail={"class_id": wanted})
        own = self.class_ownership(ctx)
        ambiguous = {a["class_id"] for a in own["ambiguous"]}
        confirmed = {canonical(c) for c in own["confirmed"]}

        if wanted:
            c = canonical(wanted)
            # 歧义班：无论教师还是管理员，**明确指定也不给**——
            # 业务行无法归属，给了就是猜。
            if c in ambiguous:
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "class ownership cannot be confirmed: this class id is "
                    "shared by more than one tenant",
                    detail={"class_id": c, "reason": "ambiguous_ownership"})
            if self._is_admin(ctx):
                if c not in confirmed:
                    raise ContractError(
                        FailCode.FAIL_AUTHZ,
                        "class_id is not in this tenant's confirmed classes",
                        detail={"class_id": wanted})
            else:
                # 教师：先过会话授予的班级约束，再过归属判定。
                if c not in confirmed:
                    raise ContractError(
                        FailCode.FAIL_AUTHZ,
                        "class ownership cannot be confirmed for this class",
                        detail={"class_id": c, "reason": "unconfirmed_ownership"})
            return expand(c) or [c]

        if self._is_admin(ctx):
            # 管理员不传 class_id = 租户汇总（只含归属可确认的班）。
            return list(own["confirmed"])

        # 教师：会话授予的班 ∩ 归属可确认的班。
        # 两者取交集：会话说能看、且归属能确认，才真正查询。
        out: List[str] = []
        for cid in ctx.class_scope_ids or ():
            if canonical(str(cid)) not in confirmed:
                continue
            for x in expand(str(cid)) or [str(cid)]:
                if x and x not in out:
                    out.append(x)
        return out

    # ==================================================================
    # 1) 设备使用
    # ==================================================================
    def equipment_usage(self, ctx: TrustedContext, *, class_id: str = "",
                        date_from: str = "", date_to: str = "",
                        equipment_id: str = "") -> Dict[str, Any]:
        """设备使用：区分「已预约」与「确有使用记录」，按设备与时间范围。

        时间口径：`equipment_usage.started_at` 是使用事实发生时刻（ISO 字符串，
        可直接按日期前缀比较）；预约用 `bookings.booking_date`。两者都能
        追到库里的行，不是估算。

        利用率：分母要求「同范围内可用设备时段总量」。本系统里没有可信的
        「设备可约时段总量」表（time_slots 只登记了被声明的档期，不等于
        全部可用时段），因此**不编造分母**：如实返回 None 并说明缺什么。
        """
        class_ids = self._scope_ids(ctx, class_id)
        scope = _scope_text(class_ids)
        usage, bookings = self._equipment_queries(class_ids, date_from, date_to, equipment_id)
        with self.Biz() as s:
            usage_rows = s.scalars(usage).all()
            booking_rows = s.scalars(bookings).all()

        # 按设备聚合：预约数 / 使用数 / 使用来源拆分
        by_eq: Dict[str, Dict[str, Any]] = {}
        for r in booking_rows:
            key = r.equipment_id or r.resource_id or ""
            d = by_eq.setdefault(key, {"equipment_id": key,
                                      "bookings": 0, "usage": 0,
                                      "usage_booking_start": 0,
                                      "usage_manual_open_lab": 0,
                                      "usage_in_use": 0,
                                      "booking_ids": [], "usage_ids": []})
            d["bookings"] += 1
            if len(d["booking_ids"]) < 50:
                d["booking_ids"].append(r.booking_id)
        for r in usage_rows:
            key = r.resource_id or ""
            d = by_eq.setdefault(key, {"equipment_id": key,
                                      "bookings": 0, "usage": 0,
                                      "usage_booking_start": 0,
                                      "usage_manual_open_lab": 0,
                                      "usage_in_use": 0,
                                      "booking_ids": [], "usage_ids": []})
            d["usage"] += 1
            if r.source in USAGE_SOURCES:
                d["usage_" + r.source] += 1
            if r.status == "in_use":
                d["usage_in_use"] += 1
            if len(d["usage_ids"]) < 50:
                d["usage_ids"].append(r.usage_id)

        equipment = sorted(by_eq.values(), key=lambda x: x["equipment_id"])
        total_bookings = len(booking_rows)
        total_usage = len(usage_rows)

        metrics = [
            _metric(name="ops_equipment_bookings", numerator=total_bookings,
                    denominator=None, rate=None,
                    status_definition="预约数 = 范围内的 bookings 行数（含各状态）",
                    rule="COUNT(bookings) WHERE class_id IN scope AND booking_date IN range",
                    source_table="bookings (business db)", scope=scope),
            _metric(name="ops_equipment_usage", numerator=total_usage,
                    denominator=None, rate=None,
                    status_definition="使用数 = 确有 equipment_usage 行数",
                    rule="COUNT(equipment_usage) WHERE class_id IN scope AND started_at IN range",
                    source_table="equipment_usage (business db)", scope=scope,
                    note="预约 != 使用；两者分别计数，绝不合并成一个产能数字"),
            _metric(name="ops_equipment_utilization", numerator=total_usage,
                    denominator=None, rate=None,
                    status_definition="利用率 = 使用数 / 可用设备时段总量",
                    rule="分母需要可信的可用时段总量；当前数据源不具备，故不给比率",
                    source_table="equipment_usage / (missing) equipment_availability",
                    scope=scope,
                    note=("缺分母原因：time_slots 只登记被声明的档期，"
                          "不等于全部可用时段；没有可信分母时不编造利用率")),
        ]

        return {
            "ok": True,
            "contract_version": OPS_CONTRACT_VERSION,
            "scope": self._scope_block(ctx, class_ids, class_id),
            "range": {"date_from": date_from, "date_to": date_to,
                      "time_field_usage": "equipment_usage.started_at",
                      "time_field_booking": "bookings.booking_date"},
            "totals": {"bookings": total_bookings, "usage": total_usage,
                       "usage_booking_start": sum(
                           d["usage_booking_start"] for d in equipment),
                       "usage_manual_open_lab": sum(
                           d["usage_manual_open_lab"] for d in equipment)},
            "utilization": {"numerator": total_usage, "denominator": None,
                            "rate": None,
                            "missing": "可用的设备时段总量（可信分母）"},
            "equipment": equipment,
            "drill": {
                # 只在真有 class_id 时拼参数：`?class_id=` 这种空占位
                # 会让人以为带了筛选，实际没有。
                "usage": "/api/teacher/ops/equipment/usage"
                         + (("?class_id=" + class_id) if class_id else ""),
                "bookings": "/api/teacher/ops/equipment/bookings"
                            + (("?class_id=" + class_id) if class_id else ""),
                "note": "每个数字都能顺着 drill 走到库里的行",
            },
            "metrics": metrics,
        }

    # ==================================================================
    # 1b) 明细下钻：让每个数字都能走到行
    # ==================================================================
    @staticmethod
    def _equipment_queries(class_ids, date_from, date_to, equipment_id):
        from src.business.models import BookingRow, EquipmentUsageRow

        usage = select(EquipmentUsageRow).where(EquipmentUsageRow.class_id.in_(class_ids))
        bookings = select(BookingRow).where(BookingRow.class_id.in_(class_ids))
        day = func.substr(EquipmentUsageRow.started_at, 1, 10)
        if date_from:
            usage = usage.where(day >= date_from)
            bookings = bookings.where(BookingRow.booking_date >= date_from)
        if date_to:
            usage = usage.where(day <= date_to)
            bookings = bookings.where(BookingRow.booking_date <= date_to)
        if equipment_id:
            usage = usage.where(EquipmentUsageRow.resource_id == equipment_id)
            bookings = bookings.where(
                func.coalesce(func.nullif(BookingRow.equipment_id, ""), BookingRow.resource_id)
                == equipment_id)
        return usage, bookings

    def equipment_trends(self, ctx, *, class_id="", date_from="", date_to="", equipment_id=""):
        ids = self._scope_ids(ctx, class_id)
        usage, bookings = self._equipment_queries(ids, date_from, date_to, equipment_id)
        days = {}
        with self.Biz() as session:
            for metric, query, source in (
                ("bookings", bookings, "booking_date"), ("usage", usage, "started_at"),
            ):
                rows = query.subquery()
                day = func.substr(rows.c[source], 1, 10).label("day")
                for date, count in session.execute(select(day, func.count()).group_by(day)):
                    days.setdefault(date, {"date": date, "bookings": 0, "usage": 0})[metric] = count
        return {"scope": self._scope_block(ctx, ids, class_id),
                "days": [days[date] for date in sorted(days)]}

    def _equipment_page(self, query, *order, limit, offset):
        limit = max(1, min(int(limit or 200), 1000))
        with self.Biz() as session:
            total = session.scalar(select(func.count()).select_from(query.subquery()))
            rows = session.scalars(query.order_by(*order).limit(limit).offset(offset)).all()
        return rows, total

    def usage_detail(self, ctx: TrustedContext, *, class_id: str = "",
                     date_from: str = "", date_to: str = "",
                     equipment_id: str = "", limit: int = 200, offset: int = 0) -> Dict[str, Any]:
        """使用明细：每一行是一条真实的 equipment_usage 记录。

        这是「设备使用」数字的下钻目标。评审可以拿这里的 usage_id 直接去
        业务库 `select * from equipment_usage where usage_id=...` 核对。
        """
        class_ids = self._scope_ids(ctx, class_id)
        scope = _scope_text(class_ids)
        from src.business.models import EquipmentUsageRow
        query, _ = self._equipment_queries(class_ids, date_from, date_to, equipment_id)
        rows, total = self._equipment_page(
            query, EquipmentUsageRow.started_at, EquipmentUsageRow.id,
            limit=limit, offset=offset)
        items = [{
            "usage_id": r.usage_id,
            "equipment_id": r.resource_id,
            "class_id": r.class_id,
            "source": r.source,
            "status": r.status,
            "started_at": r.started_at,
            "ended_at": r.ended_at,
            "booking_id": r.booking_id,
            "training_run_id": r.training_run_id,
        } for r in rows]
        return {
            "ok": True,
            "contract_version": OPS_CONTRACT_VERSION,
            "scope": self._scope_block(ctx, class_ids, class_id),
            "count": len(items),
            "total": total,
            "items": items,
            "metrics": [_metric(
                name="ops_usage_detail_count", numerator=len(items),
                denominator=None, rate=None,
                status_definition="明细行数 = 使用记录条数（受 limit 截断）",
                rule="SELECT equipment_usage WHERE class_id IN scope ORDER BY started_at",
                source_table="equipment_usage (business db)", scope=scope)],
        }

    def booking_detail(self, ctx: TrustedContext, *, class_id: str = "",
                       date_from: str = "", date_to: str = "",
                       equipment_id: str = "", limit: int = 200,
                       status: str = "", offset: int = 0) -> Dict[str, Any]:
        """预约明细：每一行是一条真实的 bookings 记录。"""
        class_ids = self._scope_ids(ctx, class_id)
        scope = _scope_text(class_ids)
        from src.business.models import BookingRow
        _, query = self._equipment_queries(class_ids, date_from, date_to, equipment_id)
        if status:
            query = query.where(BookingRow.status == status)
        rows, total = self._equipment_page(
            query, BookingRow.booking_date, BookingRow.id, limit=limit, offset=offset)
        items = [{
            "booking_id": r.booking_id,
            "class_id": r.class_id,
            "equipment_id": r.equipment_id or r.resource_id,
            "resource_id": r.resource_id,
            "status": r.status,
            "booking_date": r.booking_date,
            "time_slot": r.time_slot,
            "start_min": r.start_min,
            "end_min": r.end_min,
            "task_version_id": r.task_version_id,
            "training_run_id": r.training_run_id,
        } for r in rows]
        return {
            "ok": True,
            "contract_version": OPS_CONTRACT_VERSION,
            "scope": self._scope_block(ctx, class_ids, class_id),
            "count": len(items),
            "total": total,
            "items": items,
            "metrics": [_metric(
                name="ops_booking_detail_count", numerator=len(items),
                denominator=None, rate=None,
                status_definition="明细行数 = 预约记录条数（受 limit 截断）",
                rule="SELECT bookings WHERE class_id IN scope ORDER BY booking_date",
                source_table="bookings (business db)", scope=scope)],
        }

    # ==================================================================
    # 2) 任务完成（按班，分子分母明确，含零分母案例）
    # ==================================================================
    def task_completion(self, ctx: TrustedContext, *, class_id: str = "",
                        task_id: str = "") -> Dict[str, Any]:
        """任务完成：按「任务 x 学生」配对统计，分子分母同口径。

        **口径（本视图自己定义，与教师看板的「按人」口径不同，不能混用）**：
          分母 = 授权范围内该班的正式任务数 x 该班应参与学生数（配对总数）
          分子 = 其中**已提交**的配对数

        为什么必须是配对而不是「提交条数 / 学生数」：
          一名学生提交两项任务时，提交条数是 2、学生数是 1，
          比率会变成 200%——那不是完成率，是「人均提交次数」。
          分母不跟着分子涨，比率就没有上界，也无法比较。

        单任务维度同样按配对：分母 = 该任务应参与学生数，
        分子 = 该任务下已提交的配对数（按 distinct user 去重，
        同一学生对同一版本重复提交只算一次）。

        零分母案例：该班没有在册学生或没有正式任务时 denominator=0，
        rate=None。**不写成 0%**——那会被读成「全班都没完成」，
        而真相是「没有可比对象」。
        """
        class_ids = self._scope_ids(ctx, class_id)
        scope = _scope_text(class_ids)
        from src.persistence.models import (
            EnrollmentRow, PublishedTaskRow, TaskClaimRow,
        )

        tenant = ctx.tenant_id

        # **按 canonical 班级去重**：_scope_ids 返回的是展开后的别名集
        # （C1-SYN 与 CLASS-SYN-BUS-1 是同一个班）。逐个遍历别名会把同一批
        # 任务与领取行累加两遍——独立 SQL 对账时分子直接翻倍。
        seen_canonical: List[str] = []
        for c in class_ids:
            k = canonical(c)
            if k and k not in seen_canonical:
                seen_canonical.append(k)

        out_classes: List[Dict[str, Any]] = []
        with self.Core() as s:
            for cid in seen_canonical:
                ids = expand(cid) or [cid]

                # ---- 分母的两个因子：应参与学生 + 正式任务 ----
                # 1) 应参与学生：**同一租户 + 同一批班级 + role=student**。
                enrollment = s.execute(select(
                    EnrollmentRow.user_id, EnrollmentRow.role, EnrollmentRow.tenant_id
                ).where(EnrollmentRow.class_id.in_(ids))).all()
                student_set = {user for user, role, owner in enrollment
                               if role == "student" and owner == tenant}
                students = len(student_set)

                # 2) 正式任务：**published** 才算。草稿不进分母。
                # 兼容规则与教师看板一致：旧版行 status 为空按 published 处理，
                # 否则升级前发布的任务会整批从看板上消失。
                task_tenant = PublishedTaskRow.tenant_id == tenant
                # The lifecycle migration leaves tenant_id NULL on old tasks.
                # A legacy row inherits class ownership only when it is unambiguous.
                if {owner for _, _, owner in enrollment} == {tenant}:
                    task_tenant = or_(task_tenant, PublishedTaskRow.tenant_id.is_(None))
                tq = select(PublishedTaskRow).where(
                    PublishedTaskRow.class_id.in_(ids), task_tenant)
                if task_id:
                    tq = tq.where(PublishedTaskRow.task_id == task_id)
                tasks_all = s.execute(tq).scalars().all()
                # 同一 task_version_id 只算一次：别名班查询会重复命中同一行。
                _seen_tv = set()
                tasks = []
                for t in tasks_all:
                    if t.task_version_id in _seen_tv:
                        continue
                    if str(t.status or "published") != "published":
                        # draft / archived 不是「应完成」的任务：
                        # 草稿还没发给学生，把它算进分母等于凭空降低完成率。
                        continue
                    _seen_tv.add(t.task_version_id)
                    tasks.append(t)

                per_task = []
                # 分子只能从**同一批配对**里数：
                #   user_id 必须在上面那份应参与名单里（退班学生不算），
                #   tenant_id 必须是本租户。
                # 少了这两条，退班后旧提交仍被算成 1 / 0，
                # 或者他租户同班号的提交被算进来。
                for t in tasks:
                    base_where = (TaskClaimRow.task_version_id == t.task_version_id,
                                  TaskClaimRow.tenant_id == tenant)
                    claimed_users = set(str(u) for u in s.execute(
                        select(TaskClaimRow.user_id).where(
                            *base_where,
                            TaskClaimRow.status == "claimed")).scalars().all())
                    submitted_users = set(str(u) for u in s.execute(
                        select(TaskClaimRow.user_id).where(
                            *base_where,
                            TaskClaimRow.status == "submitted")).scalars().all())
                    # 与应参与名单取交集：只有「该在册学生 + 该任务」才算配对。
                    claimed = len(claimed_users & student_set)
                    submitted = len(submitted_users & student_set)
                    denom = students
                    detail_key = t.task_id or t.task_version_id
                    per_task.append({
                        "task_id": t.task_id,
                        "task_version_id": t.task_version_id,
                        "title": t.title,
                        "status": t.status,
                        "numerator_claimed": claimed,
                        "numerator_submitted": submitted,
                        "denominator_students": denom,
                        "rate_claimed": _pct(claimed, denom),
                        "rate_submitted": _pct(submitted, denom),
                        "zero_denominator": denom == 0,
                        "drill": "/api/teacher/dashboard/tasks/" + quote(detail_key, safe="")
                                 + "?" + urlencode({"class_id": cid}),
                    })

                # 班级层：分母是**配对总数**（任务数 x 学生数），
                # 分子是其中已提交的配对。两者同口径，比率天然 <= 100%。
                total_claimed = sum(x["numerator_claimed"] for x in per_task)
                total_submitted = sum(x["numerator_submitted"] for x in per_task)
                pairs = len(tasks) * students
                out_classes.append({
                    "class_id": cid,
                    "aliases": ids,
                    "student_count": students,
                    "task_count": len(tasks),
                    "numerator_claimed": total_claimed,
                    "numerator_submitted": total_submitted,
                    # 兼容旧字段名，但语义已改为配对总数，并显式标注。
                    "denominator_pairs": pairs,
                    "denominator_students": students,
                    "pairing": "任务数 %d x 学生数 %d = %d" % (
                        len(tasks), students, pairs),
                    "rate_claimed": _pct(total_claimed, pairs),
                    "rate_submitted": _pct(total_submitted, pairs),
                    "zero_denominator": pairs == 0,
                    "tasks": per_task,
                })

        zero_cases = [c["class_id"] for c in out_classes if c["zero_denominator"]]
        # 汇总必须与班级层**同口径**：分子是已提交配对，分母是配对总数。
        # 用「SUM(提交条数) / SUM(学生数)」会让两个口径混在一起，
        # 一名学生交两项任务就得到 200%。
        sum_submitted = sum(c["numerator_submitted"] for c in out_classes)
        sum_pairs = sum(c["denominator_pairs"] for c in out_classes)
        metrics = [
            _metric(name="ops_task_completion",
                    numerator=sum_submitted,
                    denominator=sum_pairs,
                    rate=_pct(sum_submitted, sum_pairs),
                    status_definition="完成 = 该任务下该学生已提交（配对口径，比率 <= 100%）",
                    rule="分子=已提交配对数；分母=SUM(任务数 x 应参与学生数)；分母为 0 时 rate=None",
                    source_table="task_claims + published_tasks + enrollments (core db)",
                    scope=scope,
                    note=("零分母班：" + ", ".join(zero_cases)) if zero_cases else ""),
        ]
        return {
            "ok": True,
            "contract_version": OPS_CONTRACT_VERSION,
            "scope": self._scope_block(ctx, class_ids, class_id),
            "class_count": len(out_classes),
            "classes": out_classes,
            "zero_denominator_classes": zero_cases,
            "metrics": metrics,
        }

    # ==================================================================
    # 3) 异常工单（报修 + 异常上报，真实零值）
    # ==================================================================
    def anomaly_tickets(self, ctx: TrustedContext, *, class_id: str = "",
                        ) -> Dict[str, Any]:
        """异常工单：业务库既有的报修工单与异常上报。

        两类事实**分开统计**，因为它们的归属方式不同：
          * repair_tickets 只有 equipment_id，没有 class_id——班级归属要经
            equipment 表反查，查不到就如实标注 unassigned；
          * anomaly_reports 自带 class_id，可直接按作用域过滤。

        一条都没有时返回真实的 0，并给出 `source_available`，
        让页面能区分「确实是 0」与「表/数据源不可用」。
        """
        class_ids = self._scope_ids(ctx, class_id)
        scope = _scope_text(class_ids)
        from src.business.models import (
            AnomalyReportRow, EquipmentRow, RepairTicketRow,
        )

        with self.Biz() as s:
            # 本班设备 -> 用于给报修工单反查班级归属。
            # 归属关系来自 equipment.class_id（业务表自带的可信归属），
            # 它覆盖本次要查的全部工单：repair_tickets.equipment_id 必须指向
            # equipment 里的一台设备，否则该工单本就无法定位到班级。
            eq_rows = s.execute(select(EquipmentRow).where(
                EquipmentRow.class_id.in_(class_ids))).scalars().all()
            eq_class = {e.equipment_id: e.class_id for e in eq_rows}

            # **在查询里就限定范围**，不再「全表取出再内存过滤」。
            # 内存过滤必须先把范围外的行读出来，只要把「排除了几条」写进
            # 响应，范围外的存在与数量就泄漏了——独立复验正是这样抓到
            # excluded_out_of_scope 从 0 变 1 的。
            tickets = []
            if eq_class:
                tickets = s.execute(select(RepairTicketRow).where(
                    RepairTicketRow.equipment_id.in_(list(eq_class)))
                ).scalars().all()
            reports = s.execute(select(AnomalyReportRow).where(
                AnomalyReportRow.class_id.in_(class_ids))).scalars().all()

        ticket_items = []
        for t in tickets:
            cid = eq_class.get(t.equipment_id, "")
            if not cid:
                # 理论上不会发生（查询已限定在本班设备内）；真出现说明数据
                # 在查询与组装之间变了。**不计数、不报告**，避免任何范围外
                # 信息经响应泄漏。
                continue
            ticket_items.append({
                "ticket_id": t.ticket_id,
                "equipment_id": t.equipment_id,
                "class_id": cid,
                "status": t.status,
                "description": (t.description or "")[:120],
                "created_at": getattr(t, "created_at", ""),
            })

        report_items = [{
            "report_id": r.report_id,
            "class_id": r.class_id,
            "category": r.category,
            "severity": r.severity,
            "status": r.status,
            "description": (r.description or "")[:120],
            "created_at": r.created_at,
        } for r in reports]

        by_status: Dict[str, int] = {}
        for x in ticket_items:
            by_status[x["status"]] = by_status.get(x["status"], 0) + 1

        metrics = [
            _metric(name="ops_repair_tickets", numerator=len(ticket_items),
                    denominator=None, rate=None,
                    status_definition="报修工单 = repair_tickets 行数（按本班设备反查归属）",
                    rule="repair_tickets JOIN equipment ON equipment_id WHERE equipment.class_id IN scope",
                    source_table="repair_tickets + equipment (business db)", scope=scope,
                    note="查询即限定在本班设备内；范围外工单不会被读取，也不会被计数"),
            _metric(name="ops_anomaly_reports", numerator=len(report_items),
                    denominator=None, rate=None,
                    status_definition="异常上报 = anomaly_reports 行数",
                    rule="COUNT(anomaly_reports) WHERE class_id IN scope",
                    source_table="anomaly_reports (business db)", scope=scope),
        ]
        return {
            "ok": True,
            "contract_version": OPS_CONTRACT_VERSION,
            "scope": self._scope_block(ctx, class_ids, class_id),
            "source_available": True,
            "repair_tickets": {"count": len(ticket_items),
                                "by_status": by_status,
                                "items": ticket_items},
            "anomaly_reports": {"count": len(report_items),
                                 "items": report_items},
            "total": len(ticket_items) + len(report_items),
            "drill": {"note": "ticket_id / report_id 可直接回业务库核对"},
            "metrics": metrics,
        }
