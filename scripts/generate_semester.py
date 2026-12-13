# -*- coding: utf-8 -*-
"""阶段 2：最小可复现学期生成入口。

业务问题
--------
运营看板要能「从空库重建一套合成学期数据」，并且事后能**回到原始记录核算**。
如果每次生成出来的东西都不一样（随机 ID、随机时间），就没法核对——
也就没法判断看板上那个数字到底是从哪条记录算出来的。

因此本入口的契约是：**同一组参数 + 两个空库 = 可比较的业务清单**。
做法是全部使用**确定性逻辑键**（课程码、班号、课次序号、资源名、日期、时段），
物理 ID 由服务层生成但**不参与比较**。

生什么
------
  * 一门课（`ROB-SEM`）、两个班（C1-SYN / C2-SYN）
  * 16 周学期，每周一个课次 → 16 个课次
  * 少量设备：每班 1 个整室 + 2 个工位 + 2 台设备
  * 预约样本：
      - 一条**已实际使用**（走完整生命周期：预约 -> 批准 -> 上机 -> 结束 -> 释放）
      - 一条**只预约**（停在 pending 或 approved）
  * 三个边界样本：
      - 重叠：同设备同时段第二次提交必须被拒
      - 相邻：紧接已占区间结束时刻的新预约必须成功
      - 检修：设备报修后，新预约与批准都必须被拒

为什么复用正式服务而不是直接 INSERT
----------------------------------
直接写表能造出「看起来对」的数据，但绕过业务判定就无法证明这些规则真的生效。
本入口全程调用课次/发布/预约/生命周期的**正式服务**，因此生成过程本身
就是一次业务回归：任何一条规则失效，生成会失败而不是产出错误数据。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, timedelta
from typing import Any, Dict, List

from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.business import (
    ResourceTreeService, init_db as biz_init, make_engine as biz_engine,
    make_session_factory as biz_factory, seed_business, SYN_BUS,
)
from src.business.booking import BookingService
from src.business.resource_tree import ResourceNodeInput
from src.contracts import (
    ContractError, CreateLessonInput, CreateTaskInput, FailCode, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import (
    init_db as core_init, make_engine as core_engine,
    make_session_factory as core_factory,
)
from src.persistence.seed import seed_synthetic_p01, SYN
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService

# 阶段 2：外部来源适配（OULAD / UniTime 契约样例 + 确定性合成标识）。
# 放在 scripts/ 下按路径导入——scripts 不是包。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import semester_sources as _sources  # noqa: E402

# ---------------------------------------------------------------------------
# 默认参数（同一组参数才能比较两次结果）
# ---------------------------------------------------------------------------
DEFAULT_START = "2026-09-07"      # 学期首周周一
DEFAULT_SEED = 20260907
DEFAULT_WEEKS = 16
DEFAULT_COURSE = "ROB-SEM"
DEFAULT_CLASSES = (SYN["class_1"], SYN["class_2"])

#: 数据输入模式：
#:   "builtin" —— 历史行为：课次标题由代码固定生成，排课日期只由 --start 推出。
#:   "semester" —— 新增：课次标题、排课日期/时段来自可重建的学期仿真输入
#:                 （OULAD 学习活动 + UniTime 排课结构），并记录来源指纹。
#: 默认保持 builtin，旧命令一行不改也能跑。
SOURCE_MODES = ("builtin", "semester")
DEFAULT_SOURCE_MODE = "builtin"


def _week_monday(start: str, week_index: int) -> str:
    """第 week_index 周（0 基）的周一日期。确定性、与运行时刻无关。"""
    d0 = date.fromisoformat(start)
    return (d0 + timedelta(weeks=week_index)).isoformat()


def schedule_for_class(inputs, class_id: str, lesson_no: int):
    """按契约样例的完整班级与课程键，选择覆盖该周的排课条目。"""
    if not inputs:
        return None
    for s in inputs["schedule"]:
        if s["class_key"] == f'{class_id}-{s["course"]}' and lesson_no in s["weeks"]:
            return s
    return None


def _lesson_title_and_time(inputs, schedule, lesson_no: int):
    """课次标题与上课时刻：semester 模式来自输入，builtin 模式沿用历史默认值。

    标题来自 OULAD 学习活动；**上课时刻来自本班对应的 UniTime 排课条目**。
    两者缺一就回落默认值——宁可没有来源，也不编造一个看起来像来源的值。
    """
    if inputs:
        start_time = schedule["start"] if schedule else "08:00"
        for a in inputs["activities"]:
            if a["week"] == lesson_no:
                return a["title"], start_time
        # 该周没有学习活动，但可能有排课：时刻仍然如实取排课，标题回落。
        return "第 %02d 周" % lesson_no, start_time
    return "第 %02d 周" % lesson_no, "08:00"


def _teacher(class_id: str) -> TrustedContext:
    return TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                       SYN["tenant"], [class_id],
                                       "TRC-SEM", "REQ-SEM")


def _student(class_id: str, user: str) -> TrustedContext:
    return TrustedContext.from_session(user, Role.STUDENT, SYN["tenant"],
                                       [class_id], "TRC-SEM", "REQ-SEM")


def equipment_of_class(class_id: str) -> List[str]:
    """本班设备台账里的设备 ID（按 ID 排序，结果确定）。

    设备沿用既有 equipment 表，不是 resource_nodes；因此按 class_id 直接读。
    """
    from src.contracts.class_ids import canonical
    from src.business.models import EquipmentRow
    # 用一个临时会话读——生成器在调用时还没建 business 引擎？
    # 实际调用发生在 generate() 内部，引擎已建好；这里通过模块级句柄借道。
    sf = _ACTIVE_BIZ_SF[0]
    with sf() as s:
        rows = s.execute(select(EquipmentRow)).scalars().all()
    cid = canonical(class_id)
    return sorted(r.equipment_id for r in rows
                  if canonical(r.class_id) == cid)


#: 生成期间有效的 business 会话工厂（由 generate() 设置）。
_ACTIVE_BIZ_SF: List[Any] = [None]


def build_resources(tree: ResourceTreeService, teacher: TrustedContext,
                    class_id: str, tag: str) -> Dict[str, str]:
    """每班：1 整室 + 2 工位 + 2 设备（设备沿用 equipment 表）。"""
    room = "ROOM-%s" % tag
    ws1, ws2 = "WS-%s-A" % tag, "WS-%s-B" % tag
    # **必须用本班既有设备**：equipment_1/2 属 C1，equipment_3 属 C2。
    # 之前固定取 1/2 挂给两个班，C2 的 attach 因跨班被服务层拒绝，
    # 于是 C2 实际有 0 台挂载设备（独立复验已指出）。
    owned = equipment_of_class(class_id)
    if not owned:
        raise ContractError(
            FailCode.FAIL_BUSINESS_VALIDATION,
            "no equipment seeded for class " + class_id)
    eq1 = owned[0]
    eq2 = owned[1] if len(owned) > 1 else owned[0]
    tree.create_node(teacher, ResourceNodeInput(
        node_id=room, kind="room", name="实训整室 " + tag), class_id)
    tree.create_node(teacher, ResourceNodeInput(
        node_id=ws1, kind="workstation", name="工位 A", parent_id=room), class_id)
    tree.create_node(teacher, ResourceNodeInput(
        node_id=ws2, kind="workstation", name="工位 B", parent_id=room), class_id)
    # 设备挂到工位；同一台设备只挂一次（服务层会拒绝重复挂载）。
    for eq, ws in ((eq1, ws1), (eq2, ws2)):
        try:
            tree.attach_equipment(teacher, eq, ws)
        except ContractError:
            pass  # 已挂载：幂等待之
    return {"room": room, "ws1": ws1, "ws2": ws2,
            "eq1": eq1, "eq2": eq2}


def _validate_outputs(core_path: str, biz_path: str, manifest_path: str = "") -> None:
    """生成前校验输出路径：必须互不相同、且都**不存在**。

    为什么不能直接删：这是「造演示数据」的入口，一旦被指向真实库，
    删掉就是不可恢复的数据丢失。保护已有文件比方便更重要——
    要重建就自己先删，或换个新路径。
    """
    paths = [p for p in (core_path, biz_path, manifest_path) if p]
    norm = [os.path.normcase(os.path.abspath(p)) for p in paths]
    if len(set(norm)) != len(norm):
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "core / biz / manifest must be three different paths",
            detail={"paths": paths})
    for p in paths:
        if os.path.exists(p):
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "output already exists, refusing to overwrite: " + p,
                detail={"reason_code": "output_exists", "path": p})


def _validate_params(start: str, weeks: int) -> None:
    """参数校验：日期必须是合法 ISO 日期，周数在合理范围内。"""
    from datetime import datetime as _dt
    try:
        _dt.strptime(start, "%Y-%m-%d")
    except ValueError:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "--start must be an ISO date (YYYY-MM-DD): " + str(start)) from None
    if not isinstance(weeks, int) or weeks < 1 or weeks > 60:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "--weeks must be an integer in 1..60, got " + str(weeks))


def generate(core_path: str, biz_path: str, start: str, weeks: int,
             course: str, manifest_path: str = "",
             source_mode: str = DEFAULT_SOURCE_MODE,
             seed: int = DEFAULT_SEED,
             source_inputs: Dict[str, Any] = None) -> Dict[str, Any]:
    """从**空库**生成一套最小学期，返回可比较的业务清单。

    输出路径必须互不相同且都不存在（见 `_validate_outputs`）。

    source_mode="semester" 时，课次标题与排课时段来自 `semester_sources` 的
    可重建输入；"builtin" 保持历史行为（默认，旧命令不受影响）。
    """
    if source_mode not in SOURCE_MODES:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "--source-mode must be one of %s, got %r" % (list(SOURCE_MODES),
                                                        source_mode))
    _validate_params(start, weeks)
    _validate_outputs(core_path, biz_path, manifest_path)
    os.makedirs(os.path.dirname(core_path) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(biz_path) or ".", exist_ok=True)

    ce = core_engine("sqlite:///" + core_path.replace(chr(92), "/"))
    be = biz_engine("sqlite:///" + biz_path.replace(chr(92), "/"))
    core_init(ce, seed_synthetic_p01)
    biz_init(be, seed_business)
    cs = core_factory(ce)
    bs = biz_factory(be)
    _ACTIVE_BIZ_SF[0] = bs

    lessons = LessonService(cs)
    pub = PublishService(cs)
    tree = ResourceTreeService(bs)
    bookings = BookingService(bs)
    from src.tasks.claim import ClaimService
    claims = ClaimService(cs)

    manifest: Dict[str, Any] = {
        "params": {"start": start, "weeks": weeks, "course": course,
                   "classes": list(DEFAULT_CLASSES),
                   "source_mode": source_mode, "seed": seed},
        "course": course,
        "classes": list(DEFAULT_CLASSES),
        "lessons": [], "revisions": [], "bookings": [],
        "boundaries": {},
    }

    # ---- 阶段 2：可追溯的学期仿真输入 ----
    # 只有 semester 模式才真正消费输入；builtin 模式仍会记录来源块，
    # 但明确标注该模式未使用外部输入（避免看板误以为数据来自 OULAD）。
    inputs = None
    if source_mode == "semester":
        samples = source_inputs or {}
        oulad, unitime = samples.get("oulad"), samples.get("unitime")
        inputs = _sources.build_inputs(seed, weeks, oulad=oulad, unitime=unitime)
        prov = _sources.source_provenance(seed, weeks, oulad=oulad, unitime=unitime)
        prov["used_for_generation"] = True
        manifest["source"] = prov
        manifest["inputs_digest"] = {
            "activities": [(a["week"], a["title"]) for a in inputs["activities"]],
            "schedule": [(s["class_key"], s["room_key"], s["days"],
                          s["start"], s["end"], len(s["weeks"]))
                         for s in inputs["schedule"]],
        }
    else:
        manifest["source"] = {
            "kind": "builtin",
            "used_for_generation": False,
            "note": "builtin 模式：课次标题与排课日期由代码与 --start 推出，"
                    "不消费外部输入。要用可追溯输入请加 --source-mode semester。",
        }

    # ---- 课程 / 课次 / 发布 ----
    for class_id in DEFAULT_CLASSES:
        t = _teacher(class_id)
        tag = class_id.replace("-", "")
        resources = build_resources(tree, t, class_id, tag)
        for week in range(weeks):
            monday = _week_monday(start, week)
            lesson_no = week + 1
            sched = schedule_for_class(inputs, class_id, lesson_no)
            title, at_time = _lesson_title_and_time(inputs, sched, lesson_no)
            lesson = lessons.create_lesson(t, CreateLessonInput(
                class_id=class_id, course_code=course,
                project_title="机器人搬运实训 %s" % course,
                lesson_title=title,
                sequence_no=lesson_no, scheduled_at=monday + "T" + at_time + ":00"))
            draft = pub.create_task(t, CreateTaskInput(
                class_id=class_id,
                title="第 %02d 周搬运训练" % lesson_no,
                goal="按课标完成搬运任务",
                steps=[{"title": "检查工位", "detail": "确认安全"},
                       {"title": "执行搬运", "detail": "按节拍"}]),
                operation_id="OP-SEM-%s-L%02d" % (tag, lesson_no))
            published = pub.publish_task(
                t, draft["task_id"],
                operation_id="OP-SEM-%s-L%02d-PUB" % (tag, lesson_no),
                lesson_id=lesson["lesson_id"])
            # 清单里必须记录**实际写进库的标题**，不能沿用默认值：
            # 否则看板按 manifest 追溯会显示「第 01 周」，而库里是来源标题，
            # 两边对不上——追溯链在这里断掉，且很难被发现。
            manifest["lessons"].append({
                "class_id": class_id, "week": lesson_no,
                "lesson_title": title,
                "monday": monday,
                "scheduled_at": monday + "T" + at_time + ":00",
                "lesson_id": lesson["lesson_id"],
                # 这条课次的上课时刻来自哪条排课（空 = 回落默认值）。
                "schedule_key": sched["class_key"] if sched else "",
                "schedule_interval": [sched["start"], sched["end"]] if sched else [],
            })
            manifest["revisions"].append({
                "class_id": class_id, "week": lesson_no,
                "task_version_id": published["task_version_id"],
                "lesson_id": lesson["lesson_id"],
            })
        manifest.setdefault("resource_keys", {})[class_id] = sorted(resources.keys())
        # 如实记录本班实际挂载的设备（独立复验要求核对数量）
        manifest.setdefault("mounted_equipment", {})[class_id] = [
            resources["eq1"]] + ([resources["eq2"]] if resources["eq2"] != resources["eq1"] else [])


    # ---- 预约样本：一条已使用 + 一条只预约 ----
    # **用学生身份预约**：`bookings.student_user_id` 是归属的事实来源。
    # 若用教师建，预约就属于教师，学生按正式读取入口（要求本人归属）
    # 根本查不回自己的记录——那样的种子喂不出「已预约 vs 已使用」的对照。
    c1 = DEFAULT_CLASSES[0]
    t1 = _teacher(c1)
    s1 = _student(c1, SYN["student_a"])
    eq1 = SYN_BUS["equipment_1"]
    # 日期跟随 --start，不硬编码（独立复验指出自定义学期时预约仍停在 2026-09-07）。
    used_date = start
    only_date = start

    # 已使用那条：绑定第 1 周的课次任务，走完整生命周期
    week1 = next(x for x in manifest["revisions"]
                 if x["class_id"] == c1 and x["week"] == 1)
    tv1 = week1["task_version_id"]
    claim = claims.claim(s1, tv1, operation_id="OP-SEM-CLAIM")
    run_id = claim["training_run_id"]

    # **时段必须来自本班排课**，不能写死。独立复验把一班样例改成 10:00-12:00
    # 后，课次排到了 10:00，而这里的预约仍是 08:00-10:00——
    # 「按班排课 -> 设备预约 -> 实际使用」这条链就断在中间，
    # 看板会显示「这节课 10 点开始，但学生 8 点就上机了」。
    # 找不到本班排课时才回落到历史默认值，并在清单里标明。
    used_sched = schedule_for_class(inputs, c1, 1)
    if used_sched:
        used_start, used_end = used_sched["start"], used_sched["end"]
        used_sched_key = used_sched["class_key"]
        used_time_source = "unitime.schedule"
    else:
        used_start, used_end = "08:00", "10:00"
        used_sched_key = ""
        used_time_source = "default_fallback"

    used = tree.create_resource_booking(s1, {
        "operation_id": "OP-SEM-USED", "resource_id": eq1,
        "date": used_date, "start": used_start, "end": used_end,
        "purpose": "SEM-USED 已完成搬运训练"})
    bookings.approve_booking(t1, used.record_id, "approved")
    bookings.start_training(s1, {"booking_id": used.record_id,
                                 "operation_id": "OP-SEM-USED-START",
                                 "training_run_id": run_id})
    claims.record_progress(s1, tv1, step_no=1, event="step_done",
                           note="检查工位完成", operation_id="OP-SEM-P1")
    claims.submit(s1, tv1, operation_id="OP-SEM-SUBMIT")
    bookings.finish_training(s1, {"booking_id": used.record_id,
                                  "operation_id": "OP-SEM-USED-FIN"})
    bookings.release_equipment(s1, {"booking_id": used.record_id,
                                    "operation_id": "OP-SEM-USED-REL"})
    manifest["bookings"].append({
        "label": "used", "class_id": c1, "resource_id": eq1,
        "date": used_date, "start": used_start, "end": used_end,
        "booking_id": used.record_id, "final_status": "released",
        "owner": SYN["student_a"], "training_run_id": run_id,
        "task_version_id": tv1,
        # 追溯字段：这条预约的时段来自哪条排课、关联到哪个课次/任务版本。
        # 独立 SQL 对账时按这些 ID 去查，而不是靠「看起来对」的日期时段。
        "schedule_key": used_sched_key,
        "time_source": used_time_source,
        "lesson_id": week1["lesson_id"]})

    # 只预约那条：学生预约 + 教师批准，但**不上机**。
    # 必须带上 task_version_id 绑定到本课次：否则它既无训练运行又无任务版本，
    # 在事实读取的归属校验里无法与「这次课」关联（会被正确拒绝）。
    # 用 BookingService.create_booking（支持 task_version_id 与时段三元组）。
    # 该入口要求时段已登记在目录里，因此先登记 14:00-16:00 这一档。
    # 目录是「时段可约」的声明，登记它正是造学期数据的一部分。
    from src.business.booking_slots import build_time_slot
    from src.business.models import TimeSlotRow
    with bs() as _s:
        _exists = _s.execute(
            select(TimeSlotRow).where(
                TimeSlotRow.equipment_id == eq1,
                TimeSlotRow.date == only_date,
                TimeSlotRow.start == "14:00")).scalars().first()
        if _exists is None:
            _s.add(build_time_slot(eq1, only_date, "14:00", "16:00", capacity=1))
            _s.commit()
    only = bookings.create_booking(s1, {
        "operation_id": "OP-SEM-ONLY",
        "equipment_id": eq1,
        "time_slot": only_date + " 14:00",
        "purpose": "SEM-ONLY 仅预约未使用",
        "task_version_id": tv1,
        "slot_date": only_date, "slot_start": "14:00", "slot_end": "16:00"})
    bookings.approve_booking(t1, only.record_id, "approved")
    manifest["bookings"].append({
        "label": "booking_only", "class_id": c1, "resource_id": eq1,
        "date": only_date, "start": "14:00", "end": "16:00",
        "booking_id": only.record_id, "final_status": "approved",
        "owner": SYN["student_a"], "training_run_id": "",
        "task_version_id": ""})
    # ---- 三个边界 ----
    b = {}

    # ---- 边界基准：用 only（14:00-16:00，approved 仍占用）作参照 ----
    # 注意：used 那条最后是 released，**已经释放资源**，不能当重叠基准——
    # 拿它做基准会得到「重叠没被拒、相邻没成功」的假象，因为根本没有占用。
    base_start, base_end = "14:00", "16:00"

    # 1) 重叠：与已占用区间部分重叠，必须被拒
    try:
        tree.create_resource_booking(s1, {
            "operation_id": "OP-SEM-OVERLAP", "resource_id": eq1,
            "date": only_date, "start": "15:00", "end": "17:00",
            "purpose": "SEM-OVERLAP 应被拒"})
        b["overlap"] = {"rejected": False,
                        "base_interval": [base_start, base_end]}
    except ContractError as exc:
        b["overlap"] = {"rejected": True,
                        "fail_code": exc.fail_code.value,
                        "reason_code": (exc.detail or {}).get("reason_code", ""),
                        "base_interval": [base_start, base_end]}

    # 2) 相邻：紧接已占区间结束时刻（16:00）起，半开区间不重叠，必须成功
    try:
        adj = tree.create_resource_booking(s1, {
            "operation_id": "OP-SEM-ADJACENT", "resource_id": eq1,
            "date": only_date, "start": "16:00", "end": "18:00",
            "purpose": "SEM-ADJACENT 相邻应成功"})
        b["adjacent"] = {"accepted": True, "booking_id": adj.record_id,
                        "base_interval": [base_start, base_end]}
    except ContractError as exc:
        b["adjacent"] = {"accepted": False, "fail_code": exc.fail_code.value,
                        "reason_code": (exc.detail or {}).get("reason_code", "")}
    # 3) 检修：报修后新预约与批准都必须被拒
    maintenance_date = _week_monday(start, weeks - 1)
    eq2 = SYN_BUS["equipment_2"]
    before = tree.create_resource_booking(t1, {
        "operation_id": "OP-SEM-MAINT-PRE", "resource_id": eq2,
        "date": maintenance_date, "start": "08:00", "end": "10:00",
        "purpose": "SEM-MAINT 报修前预约"})
    repair_out = bookings.report_repair(t1, {"equipment_id": eq2,
                                              "description": "SEM 检修演示"})
    ticket_id = repair_out.record_id
    # 3a) 检修后新预约被拒
    try:
        tree.create_resource_booking(t1, {
            "operation_id": "OP-SEM-MAINT-NEW", "resource_id": eq2,
            "date": maintenance_date, "start": "14:00", "end": "16:00",
            "purpose": "SEM-MAINT 检修中应被拒"})
        b["maintenance_new"] = {"rejected": False}
    except ContractError as exc:
        b["maintenance_new"] = {"rejected": True,
                                 "fail_code": exc.fail_code.value,
                                 "reason_code": (exc.detail or {}).get("reason_code", "")}
    # 3b) 检修前已提交的那笔，审批时必须被拒
    try:
        bookings.approve_booking(t1, before.record_id, "approved")
        b["maintenance_approve"] = {"rejected": False}
    except ContractError as exc:
        b["maintenance_approve"] = {"rejected": True,
                                     "fail_code": exc.fail_code.value,
                                     "reason_code": (exc.detail or {}).get("reason_code", "")}
    # 收尾：用**报修返回的真实工单号**关单，并核对设备状态确实回到 available。
    # 之前写死 "TK-SEM" 关的是不存在的工单，异常被吞掉，设备一直是 in_repair、
    # 工单一直是 open（独立复验已指出）。
    bookings.close_repair(t1, ticket_id)
    from src.business.models import EquipmentRow, RepairTicketRow
    with bs() as _s:
        _eq = _s.execute(select(EquipmentRow).where(
            EquipmentRow.equipment_id == eq2)).scalars().first()
        _tk = _s.execute(select(RepairTicketRow).where(
            RepairTicketRow.ticket_id == ticket_id)).scalars().first()
    b["maintenance_closed"] = {
        "ticket_id": ticket_id,
        "ticket_status": getattr(_tk, "status", ""),
        "equipment_status": getattr(_eq, "status", ""),
    }
    if getattr(_eq, "status", "") != "available" or getattr(_tk, "status", "") != "closed":
        raise ContractError(
            FailCode.FAIL_DB,
            "maintenance cleanup failed: equipment=%s ticket=%s"
            % (getattr(_eq, "status", ""), getattr(_tk, "status", "")))

    # ---- 阶段 2：来自排课输入的冲突，必须由正式规则拒绝 ----
    # 这一段是「输入 -> 冲突 -> 拒绝 -> 库里没有多余预约」的完整追溯链：
    #   排课条目（UniTime 结构）-> 尝试按该条目预约 -> 正式规则拒绝
    #   -> 读回 SQL 证明预约总数没有变化。
    if inputs:
        b["schedule_conflict"] = _schedule_conflict_case(
            tree, bookings, bs, s1, t1, inputs, start)

    # ---- 边界结果必须符合预期，否则**让生成失败** ----
    # 之前只把结果记进清单、由测试去断言；一旦期望变了（或规则失效），
    # 生成仍会「成功」并产出看似正常的学期。这里改成硬校验：
    # 只捕获**预期内的业务拒绝**，两个拒绝场景或相邻场景不符合预期就抛错。
    _assert_boundaries(b)

    manifest["boundaries"] = b
    return manifest


def _schedule_conflict_case(tree, bookings, bs, student, teacher, inputs,
                            start: str) -> Dict[str, Any]:
    """把排课输入里那条**故意重叠**的条目交给正式规则，必须被拒。

    为什么这比「随手造一笔重叠预约」更有说服力：
    冲突来自**输入数据本身**（同一房间 08:00-10:00 与 09:00-11:00），
    不是为了让测试通过而临时编出来的。评审可以顺着 room_key 追回样例。

    返回的证据包含：输入条目、拒绝码、以及拒绝前后预约总数（必须相等）。
    """
    from sqlalchemy import text as _text

    def _booking_count():
        with bs() as s:
            return s.execute(_text("select count(*) from bookings")).scalar()

    base = inputs["schedule"][0]
    conflict = inputs["conflicts"][0]
    # 基准：先按第一条排课真的占住房间（正式服务，非直接 INSERT）。
    before = _booking_count()
    base_out = tree.create_resource_booking(student, {
        "operation_id": "OP-SEM-SCHED-BASE",
        "resource_id": base["room_key"],
        "date": start, "start": base["start"], "end": base["end"],
        "purpose": "SEM-SCHED 排课基准 " + base["class_key"]})
    after_base = _booking_count()

    # 冲突：同一房间重叠时段，必须被正式规则拒绝。
    rejected = False
    fail_code = ""
    reason_code = ""
    try:
        tree.create_resource_booking(student, {
            "operation_id": "OP-SEM-SCHED-CONFLICT",
            "resource_id": conflict["room_key"],
            "date": start, "start": conflict["start"], "end": conflict["end"],
            "purpose": "SEM-SCHED 冲突应被拒 " + conflict["class_key"]})
    except ContractError as exc:
        rejected = True
        fail_code = exc.fail_code.value
        reason_code = (exc.detail or {}).get("reason_code", "")
    after_conflict = _booking_count()

    out = {
        "source": "unitime.schedule",
        "base_entry": {"class_key": base["class_key"],
                       "room_key": base["room_key"],
                       "interval": [base["start"], base["end"]],
                       "booking_id": base_out.record_id},
        "conflict_entry": {"class_key": conflict["class_key"],
                           "room_key": conflict["room_key"],
                           "interval": [conflict["start"], conflict["end"]]},
        "rejected": rejected,
        "fail_code": fail_code,
        "reason_code": reason_code,
        "booking_count": {"before_base": before,
                          "after_base": after_base,
                          "after_conflict": after_conflict},
    }
    # 硬校验：必须被拒、必须是资源冲突、库里绝不能多出一笔。
    if not rejected:
        raise ContractError(
            FailCode.FAIL_BUSINESS_VALIDATION,
            "schedule conflict was accepted; input-driven conflict is not enforced",
            detail=out)
    if reason_code != "resource_conflict":
        raise ContractError(
            FailCode.FAIL_BUSINESS_VALIDATION,
            "schedule conflict rejected for the wrong reason: %r" % reason_code,
            detail=out)
    if after_conflict != after_base:
        raise ContractError(
            FailCode.FAIL_DB,
            "rejected conflict still changed the booking count: %s -> %s"
            % (after_base, after_conflict), detail=out)
    return out


def _assert_boundaries(b: Dict[str, Any]) -> None:
    """校验三个边界的结果；不符即抛 ContractError（而不是静默产数据）。"""
    problems = []
    if not b["overlap"].get("rejected"):
        problems.append("overlap was accepted (should be rejected)")
    elif b["overlap"].get("reason_code") != "resource_conflict":
        problems.append("overlap rejected but reason=%r" % b["overlap"].get("reason_code"))
    if not b["adjacent"].get("accepted"):
        problems.append("adjacent slot was rejected (should be accepted)")
    if not b["maintenance_new"].get("rejected"):
        problems.append("new booking during maintenance was accepted")
    elif b["maintenance_new"].get("reason_code") != "resource_in_maintenance":
        problems.append("maintenance new rejected but reason=%r"
                        % b["maintenance_new"].get("reason_code"))
    if not b["maintenance_approve"].get("rejected"):
        problems.append("approval during maintenance was accepted")
    if problems:
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                            "boundary expectations not met: " + "; ".join(problems),
                            detail={"problems": problems, "boundaries": b})


def summarize(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """把清单压成计数摘要（比较两次生成时只看这个）。"""
    return {
        "course": manifest["course"],
        "classes": len(manifest["classes"]),
        "lessons": len(manifest["lessons"]),
        "revisions": len(manifest["revisions"]),
        # 4 笔实际预约 = 2 笔代表样本（已使用/仅预约）+ 相邻成功 1 笔
        # + 检修前那 1 笔（pending，审批被拒）。
        "bookings_total": len(manifest["bookings"]) + 2,
        "bookings_samples": len(manifest["bookings"]),
        "bookings_sample_labels": [x["label"] for x in manifest["bookings"]],
        "mounted_equipment": manifest.get("mounted_equipment", {}),
        # 以实际效果为准：--seed 影响合成人物标识（deterministic_sha256），
        # 不影响课程/课次/排课/预约结构；同一 seed 两次生成完全一致。
        "seed_note": ("semester 模式的 --seed 用于中间输入中的合成人物资料；"
                      "业务库使用固定演示身份"),
        "per_class_lessons": {
            c: len([x for x in manifest["lessons"] if x["class_id"] == c])
            for c in manifest["classes"]},
        "week_range": [manifest["lessons"][0]["monday"],
                        manifest["lessons"][-1]["monday"]],
        "boundaries": manifest["boundaries"],
        "source_mode": manifest["params"].get("source_mode", "builtin"),
        "source_kind": (manifest.get("source") or {}).get("kind"),
        "source_used": (manifest.get("source") or {}).get("used_for_generation"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="最小可复现学期生成")
    ap.add_argument("--core", required=True, help="core SQLite 路径（会被重建）")
    ap.add_argument("--biz", required=True, help="business SQLite 路径（会被重建）")
    ap.add_argument("--start", default=DEFAULT_START, help="学期首周周一")
    ap.add_argument("--weeks", type=int, default=DEFAULT_WEEKS)
    ap.add_argument("--course", default=DEFAULT_COURSE)
    ap.add_argument("--manifest", default="", help="可选：把完整清单独到 JSON")
    ap.add_argument("--source-mode", default=DEFAULT_SOURCE_MODE,
                    choices=list(SOURCE_MODES),
                    help="builtin（默认，历史行为）| semester（可追溯输入）")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED,
                    help="合成标识种子；只影响人物标识，不改变业务结构")
    a = ap.parse_args()

    manifest = generate(a.core, a.biz, a.start, a.weeks, a.course, a.manifest,
                        source_mode=a.source_mode, seed=a.seed)
    summary = summarize(manifest)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if a.manifest:
        with open(a.manifest, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        print("manifest -> " + a.manifest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
