# -*- coding: utf-8 -*-
"""V2-D01-B：真实训练进度计算（纯函数，无 IO、无 ORM、无 src.persistence 导入）。

为什么是纯函数
--------------
旧实现 `src/persistence/repository.py:117` 直接写死
`self_reported_progress="合成进度：已完成第 1 步"`，于是**任何**学生的任何状态
都显示"已完成第 1 步"。这不是"算错了"，而是根本没有计算。

现在把计算收敛到一个纯函数里，两条读路径共用同一份逻辑：
  1. 权威读路径 `TrainingRepository.get_training_progress`（Lead 维护）
  2. 新 HTTP 接口 `GET /api/student/tasks/{tv}/progress`

为什么不能 import src.persistence
--------------------------------
persistence/__init__ -> repository -> tasks.progress -> persistence.models
会形成循环导入。因此这里只接受**普通值**，由调用方查库后传入。

进度的定义（唯一权威口径）
------------------------
  total_steps     = 任务定义的步骤总数（steps_json 长度）
  completed_steps = 该 run 下 event='step_done' 的 DISTINCT step_no 数量
  current_step    = 第一个尚未完成的步骤号；全部完成时等于 total_steps
  percent         = completed_steps * 100 // total_steps（整数向下取整；total=0 -> 0）

绝不存"百分比"到数据库：派生值一旦落库就会与事实漂移，这正是旧缺陷的根因。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

#: 被视为"完成一步"的事件名。其它事件（如 note_only）只是过程记录，不计入进度。
STEP_DONE_EVENT = "step_done"

#: 领取状态（与 task_claims.status 冻结取值一致，只有两个）。
CLAIM_STATUS_CLAIMED = "claimed"
CLAIM_STATUS_SUBMITTED = "submitted"
CLAIM_STATUSES = (CLAIM_STATUS_CLAIMED, CLAIM_STATUS_SUBMITTED)


def completed_step_numbers(step_nos: Iterable[int], *, total_steps: int = 0) -> List[int]:
    """把事件里的 step_no 收敛成"已完成的步骤号"（去重、升序、限定范围）。

    为什么要限定范围：历史/异常事件可能带着越界 step_no（例如任务改版后步骤
    从 5 步缩到 3 步）。越界值如果计入，percent 会超过 100，进度就成了谎话。
    这里直接丢弃越界值，宁可少算也不少算。
    """
    out = set()
    for raw in step_nos or []:
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n < 1:
            continue
        if total_steps and n > total_steps:
            continue
        out.add(n)
    return sorted(out)


def compute_progress_summary(
    *,
    task_version_id: str,
    training_run_id: str,
    claim_status: str,
    total_steps: int,
    completed_step_nos: Optional[Iterable[int]] = None,
    difficulty_count: int = 0,
    events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """由真实行计算进度摘要。返回 StudentProgressOutput 的等价 dict。

    参数全部是普通值，因此本函数可被 persistence 层与 HTTP 层共用，
    且可以脱离数据库单测。
    """
    total = max(int(total_steps or 0), 0)
    done = completed_step_numbers(completed_step_nos or [], total_steps=total)
    completed = len(done)
    # percent 永远由 completed/total 现算，不接受外部传入的百分比。
    percent = (completed * 100 // total) if total > 0 else 0
    # current_step：第一个未完成的步骤号；全部完成则停在 total_steps。
    current = total
    for n in range(1, total + 1):
        if n not in done:
            current = n
            break
    submitted = str(claim_status or "") == CLAIM_STATUS_SUBMITTED
    return {
        "task_version_id": str(task_version_id or ""),
        "training_run_id": str(training_run_id or ""),
        "claim_status": str(claim_status or ""),
        "total_steps": total,
        "completed_steps": completed,
        "current_step": current,
        "percent": percent,
        "submitted": submitted,
        "difficulty_count": max(int(difficulty_count or 0), 0),
        "progress_text": progress_text(
            total_steps=total, completed_steps=completed,
            current_step=current, percent=percent, submitted=submitted),
        "events": list(events or []),
    }


def progress_text(*, total_steps: int, completed_steps: int,
                  current_step: int, percent: int, submitted: bool) -> str:
    """给人看的一句话进度，由同一组真实数字拼出（不含任何硬编码结论）。"""
    if total_steps <= 0:
        base = "任务未定义步骤，暂无进度可计算"
    elif completed_steps >= total_steps:
        base = "已完成全部 %d 步（%d%%）" % (total_steps, percent)
    else:
        base = "已完成 %d/%d 步（%d%%），当前第 %d 步" % (
            completed_steps, total_steps, percent, current_step)
    return base + ("，已提交" if submitted else "，未提交")
