# -*- coding: utf-8 -*-
"""生成"下一课教学调整建议"可审查样本：多种真实学情场景 + 落盘 JSON/Markdown。"""
import json, os, sys
sys.path.insert(0, os.path.abspath("."))
from src.teaching.adjustment import build_adjustment_advice

OUT = os.path.join("reports", "core_business", "release02_teaching_advice")
os.makedirs(OUT, exist_ok=True)

CASES = [
    {
        "case_id": "SYN-LOW-PROGRESS",
        "note": "场景1：学生只完成 1/3 步且未提交（对应真实种子 TR-SYN-A / TV-SYN-001）",
        "lesson_title": "第4周【任务3：目标点与运动指令】",
        "task_version_id": "TV-SYN-001",
        "student_state": {
            "steps_done": 1, "steps_total": 3, "submitted": False,
            "difficulties": ["坐标系方向判断错误", "MoveL 报错不知道怎么读"],
        },
        "booking_state": {"available_slots": 2},
    },
    {
        "case_id": "SYN-HIGH-PROGRESS",
        "note": "场景2：已完成全部步骤并提交（证明规则不是单向的）",
        "lesson_title": "第4周【任务3：目标点与运动指令】",
        "task_version_id": "TV-SYN-001",
        "student_state": {
            "steps_done": 3, "steps_total": 3, "submitted": True, "difficulties": [],
        },
        "booking_state": {"available_slots": 2},
    },
    {
        "case_id": "SYN-NO-EQUIPMENT",
        "note": "场景3：设备全被占用/检修 -> 实训环节需改方案",
        "lesson_title": "第5周【任务4：程序模块与例行程序】",
        "task_version_id": "TV-SYN-001",
        "student_state": {
            "steps_done": 2, "steps_total": 3, "submitted": False,
            "difficulties": ["模块调用顺序记不住"],
        },
        "booking_state": {"available_slots": 0},
    },
]


cases_out = []
for c in CASES:
    adv = build_adjustment_advice(
        lesson_title=c["lesson_title"], task_version_id=c["task_version_id"],
        student_state=c["student_state"], booking_state=c.get("booking_state"))
    adv["case_id"] = c["case_id"]
    adv["case_note"] = c["note"]
    cases_out.append(adv)

empty = build_adjustment_advice(
    lesson_title="第1周【任务1：RobotStudio 快速体验】",
    task_version_id="TV-SYN-EMPTY",
    student_state={"steps_done": 0, "steps_total": 0, "submitted": False, "difficulties": []})
empty["case_id"] = "SYN-NO-DATA"
empty["case_note"] = "场景0：无进度数据 -> 明确拒绝自动结论"
cases_out.insert(0, empty)

BT = chr(96)
md = ["# 下一课教学调整建议（样本）", "",
      "> 依据：真实 core 域表结构（training_runs / published_tasks / task_claims /",
      "> training_progress_events / difficulty_records）推导，**纯确定性规则，非 LLM 生成**。",
      "> 生成器：src/teaching/adjustment.py · 规则来源：synthetic（合成，非真实校规）", ""]
for c in cases_out:
    md.append("## " + c["case_id"] + " — " + c["case_note"])
    md.append("")
    md.append("- 状态：" + BT + c["status"] + BT)
    md.append("- 结论：" + c["summary"])
    md.append("")
    if c["advice"]:
        md.append("| 建议动作 | 理由 | 依据 | 置信度 |")
        md.append("|---|---|---|---|")
        for a in c["advice"]:
            md.append("| " + a["action"] + " | " + a["reason"] + " | " + BT + a["basis"] + BT + " | " + a["confidence"] + " |")
    else:
        md.append("_本条无自动建议（数据不足，交教师判断）。_")
    md.append("")
    if c["risks"]:
        md.append("**风险提示**")
        for r in c["risks"]:
            md.append("- " + r)
        md.append("")

payload = {"generated_by": "scripts/release02_teaching_advice.py",
           "rule_source": "synthetic（非真实校规/学情模型）",
           "generator": "deterministic-rule-v1 (no LLM)",
           "requires_teacher_confirmation": True,
           "cases": cases_out}
with open(os.path.join(OUT, "next_lesson_adjustment.json"), "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2, ensure_ascii=False)
with open(os.path.join(OUT, "next_lesson_adjustment.md"), "w", encoding="utf-8") as f:
    f.write(chr(10).join(md))

print("cases:", len(cases_out))
for c in cases_out:
    print(" ", c["case_id"], "|", c["status"], "| advice=", len(c["advice"]))
print("written ->", OUT)
