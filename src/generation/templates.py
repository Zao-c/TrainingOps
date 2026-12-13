from __future__ import annotations
from typing import Dict, List
from .models import GenerationRequest, MaterialRef, SlideOutline

NL = chr(10)


def _bullets(items: List[str]) -> str:
    if not items:
        return "- （暂无）"
    return NL.join("- " + x for x in items)


def _refs_lines(refs: List[MaterialRef]) -> str:
    if not refs:
        return "- （无已授权资料引用；本节不虚构来源）"
    return NL.join(
        "- [" + m.evidence_id + "] " + m.title + "：" + (m.summary or "（无摘要）")
        for m in refs
    )


def split_period(minutes: int) -> Dict[str, int]:
    """确定性时间分配，四项之和恒等于 minutes（minutes >= 4）。"""
    intro = max(1, minutes // 10)
    summary = max(1, minutes // 10)
    practice = max(1, minutes * 45 // 100)
    explain = minutes - intro - practice - summary
    if explain < 1:
        practice = max(1, minutes - intro - summary - 1)
        explain = minutes - intro - practice - summary
    return {"导入": intro, "讲解": explain, "实操": practice, "总结": summary}


def build_task_book(req: GenerationRequest, refs: List[MaterialRef], disclaimer: str) -> str:
    lines = [
        "# 项目任务书（草稿·合成数据）",
        "",
        "## 1. 任务名称",
        req.lesson_title,
        "",
        "## 2. 任务目标",
        req.goal,
        "",
        "## 3. 适用课次版本与班级",
        "- 课次任务版本：" + req.task_version_id,
        "- 班级范围：" + req.class_id,
        "",
        "## 4. 任务步骤",
        _bullets(list(req.steps)),
        "",
        "## 5. 授权资料引用",
        _refs_lines(refs),
        "",
        "## 6. 交付物与评价建议",
        "- 学生按步骤完成实训操作并提交过程记录（自报）。",
        "- 教师核验后才可记为已核验成果；学生自报不等于教师核验。",
        "",
        "## 7. 安全与合规提示",
        "- 本任务书为草稿，需授课教师人工复核（needs_human_review=true）。",
        "- " + disclaimer,
    ]
    return NL.join(lines)


def build_lesson_plan(req: GenerationRequest, refs: List[MaterialRef], disclaimer: str) -> str:
    p = split_period(req.period_minutes)
    time_lines = [
        "- 导入（" + str(p["导入"]) + " 分钟）：说明本节任务来自已发布课次版本。",
        "- 讲解（" + str(p["讲解"]) + " 分钟）：按任务步骤逐条讲操作要点。",
        "- 实操（" + str(p["实操"]) + " 分钟）：学生动手，过程记录为自报，不自动判掌握。",
        "- 总结（" + str(p["总结"]) + " 分钟）：教师核验与反馈，区分自报与核验。",
    ]
    lines = [
        "# 教案（草稿·合成数据）",
        "",
        "## 1. 基本信息",
        "- 课题：" + req.lesson_title,
        "- 课次任务版本：" + req.task_version_id,
        "- 班级范围：" + req.class_id,
        "- 课时：" + str(req.period_minutes) + " 分钟",
        "",
        "## 2. 教学目标",
        req.goal,
        "",
        "## 3. 教学主线与知识点",
        _bullets(list(req.steps)),
        "",
        "## 4. 时间分配（合计 " + str(sum(p.values())) + " 分钟）",
        _bullets(time_lines).replace("- - ", "- "),
        "",
        "## 5. 资料与依据",
        _refs_lines(refs),
        "",
        "## 6. 自报与核验边界",
        "- 学生困难/进度记录状态为 student_reported，教师显式核验后才变 teacher_verified。",
        "- 本教案不产生、不推断任何教师核验结论。",
        "",
        "## 7. 人工复核提示",
        "- " + disclaimer,
    ]
    return NL.join(lines)


def build_ppt_outline(
    req: GenerationRequest, refs: List[MaterialRef], disclaimer: str
) -> List[SlideOutline]:
    slides: List[SlideOutline] = []
    slides.append(SlideOutline(
        index=1,
        title="封面：" + req.lesson_title,
        bullets=["课次任务版本：" + req.task_version_id, "班级范围：" + req.class_id],
        speaker_note="开场说明本节任务来自已发布课次版本，不即兴改写任务目标。",
    ))
    idx = 2
    for i, step in enumerate(req.steps, start=1):
        slides.append(SlideOutline(
            index=idx,
            title="步骤 " + str(i) + "：" + step,
            bullets=[
                "操作要点：按任务书第 " + str(i) + " 步执行",
                "记录要求：学生自报进度需留痕，不自动判掌握",
            ],
            speaker_note="逐步演示；强调学生自报与教师核验的区别，不替学生判定掌握。",
        ))
        idx += 1
    ref_bullets = [("[" + m.evidence_id + "] " + m.title) for m in refs]
    if not ref_bullets:
        ref_bullets = ["（无已授权资料；本页不列引用，不虚构来源）"]
    slides.append(SlideOutline(
        index=idx,
        title="资料与依据",
        bullets=ref_bullets,
        speaker_note="只展示已授权且属于当前课次版本的资料；未授权资料不得作为依据。",
    ))
    idx += 1
    slides.append(SlideOutline(
        index=idx,
        title="小结与人工复核",
        bullets=["学生自报 ≠ 教师核验", "本大纲为草稿，需教师复核后使用", disclaimer],
        speaker_note="收尾提醒：" + disclaimer,
    ))
    return slides
