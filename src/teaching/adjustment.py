# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P2: 下一课教学调整建议（真实进度驱动）。

定位
----
这是**动态教学计划生成的基线样本**，不是营销文案。它的每一条建议都必须能从
真实数据里指回依据，否则不写入：
  * 完成步数 / 总步数  <- training_progress_events(event='step_done')
  * 提交状态           <- task_claims.status
  * 学生自报困难       <- difficulty_records.summary（教师核验状态另表）
  * 预约/设备占用      <- business 域 bookings + equipment（跨库用字符串镜像）

设计原则（刻意保持"可审查"而不是"看起来智能"）
------------------------------------------------
1. 不做 LLM 自由发挥：本轮无可用视觉/语言模型凭据（见视觉接入报告），
   因此这里是**确定性规则**，每条建议带 `basis`（依据）与 `confidence`；
2. 规则不足时明确输出「无足够数据，建议人工判断」，绝不编造学情；
3. 输出结构固定为：现状 -> 证据 -> 建议 -> 风险提示 -> 待教师确认项。

用法：
    from src.teaching.adjustment import build_adjustment_advice
"""
from __future__ import annotations
from typing import Any, Dict, List

#: 完成度阈值（合成教学规则，非真实校规）。
LOW_COMPLETION = 0.4
HIGH_COMPLETION = 0.85


def _pct(done: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(done / float(total), 3)


def build_adjustment_advice(*, lesson_title: str, task_version_id: str,
                            student_state: Dict[str, Any],
                            booking_state: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """由真实进度数据推导"下一课怎么调"。纯函数，不读文件不联网。"""
    done = int(student_state.get("steps_done") or 0)
    total = int(student_state.get("steps_total") or 0)
    submitted = bool(student_state.get("submitted"))
    difficulties: List[str] = list(student_state.get("difficulties") or [])
    completion = _pct(done, total)

    evidence: List[Dict[str, Any]] = [
        {"item": "完成步数", "value": done, "basis": "training_progress_events(step_done)"},
        {"item": "总步数", "value": total, "basis": "published_tasks.steps_json"},
        {"item": "完成率", "value": completion, "basis": "done/total 派生（不落库）"},
        {"item": "提交状态", "value": "submitted" if submitted else "claimed",
         "basis": "task_claims.status"},
        {"item": "自报困难条数", "value": len(difficulties),
         "basis": "difficulty_records（学生自报，未经教师核验）"},
    ]

    advice: List[Dict[str, Any]] = []
    risks: List[str] = []

    if total <= 0:
        return {
            "lesson_title": lesson_title, "task_version_id": task_version_id,
            "status": "insufficient_data",
            "summary": "无足够数据：该任务未定义步骤或学生尚未开始，建议人工判断后制定调整方案。",
            "evidence": evidence, "advice": [], "risks": ["数据不足，任何自动结论都不可靠"],
            "requires_teacher_confirmation": True,
            "generator": "deterministic-rule-v1 (no LLM)",
        }

    # ---- 规则 1：完成度偏低 -> 下次课补基础，不推新课 ----
    if completion < LOW_COMPLETION:
        advice.append({
            "action": "下次课先用 15 分钟补上一次课的基础步骤，再引入新任务",
            "reason": "完成率 %.0f%% 低于 %.0f%% 阈值" % (completion * 100, LOW_COMPLETION * 100),
            "basis": "steps_done=%d / steps_total=%d" % (done, total),
            "confidence": "high" if done == 0 else "medium",
        })
        risks.append("基础未达标的同学直接进入新任务，大概率在同一处再次卡住")

    # ---- 规则 2：完成度很高 -> 增加拓展任务，避免空转 ----
    elif completion >= HIGH_COMPLETION:
        advice.append({
            "action": "为已完成的学生追加 1 个拓展任务（改变约束条件重做一遍）",
            "reason": "完成率 %.0f%% 达到 %.0f%% 阈值" % (completion * 100, HIGH_COMPLETION * 100),
            "basis": "steps_done=%d / steps_total=%d" % (done, total),
            "confidence": "high" if completion >= 0.99 else "medium",
        })

    # ---- 规则 3：未提交 -> 先解决提交动作本身 ----
    if not submitted:
        advice.append({
            "action": "把'如何提交'纳入下次课开场检查清单，逐个确认已提交",
            "reason": "该任务仍处于 claimed 状态，未提交",
            "basis": "task_claims.status=claimed",
            "confidence": "high",
        })
        risks.append("未提交不等于未完成，但也可能是完成后忘了提交，需当面核对")

    # ---- 规则 4：困难集中在某类关键词 -> 针对性讲评 ----
    if difficulties:
        advice.append({
            "action": "下次课针对学生自报困难做集中讲评（不点名，按类别讲）",
            "reason": "存在 %d 条学生自报困难" % len(difficulties),
            "basis": "difficulty_records.summary（未经教师核验）",
            "confidence": "medium",
        })
        risks.append("自报困难尚未经教师核验，讲评前需先判断哪些是共性、哪些是个别")

    # ---- 规则 5：设备/预约状态影响排课 ----
    if booking_state:
        avail = int(booking_state.get("available_slots") or 0)
        if avail == 0:
            advice.append({
                "action": "下次课改为仿真/桌面推演方案，或提前调整设备检修安排",
                "reason": "目标时段可用设备时段为 0",
                "basis": "bookings/equipment/time_slots（业务域，合成数据）",
                "confidence": "high",
            })
            risks.append("设备不可用会直接导致实训环节无法开展")

    return {
        "lesson_title": lesson_title,
        "task_version_id": task_version_id,
        "status": "ok",
        "completion_rate": completion,
        "summary": "完成率 %.0f%%（%d/%d），提交状态 %s，自报困难 %d 条。"
                   % (completion * 100, done, total,
                      "已提交" if submitted else "未提交", len(difficulties)),
        "evidence": evidence,
        "advice": advice,
        "risks": risks,
        "rule_source": "synthetic（合成教学规则，非真实校规/学情模型）",
        "requires_teacher_confirmation": True,
        "generator": "deterministic-rule-v1 (no LLM)",
    }
