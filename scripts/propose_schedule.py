# -*- coding: utf-8 -*-
"""阶段 4：排程提案的可重跑入口。

输入：阶段 2 学期库（`generate_semester.py --source-mode semester`）。
输出：每个待排课次的结论——排在哪，或为什么排不进去。

为什么固定样本：验收要求「同一固定样本比较原安排与提案结果」。
样本写死在 `SAMPLE_REQUESTS`，不从随机数生成，因此每次运行的输入完全相同。

只读：本脚本不创建任何预约。教师审核后走正式预约入口落库。

用法：
    python scripts/propose_schedule.py --core <core.db> --biz <core.db-bus.db>
        [--json <输出路径>]
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.business import (
    ResourceTreeService, make_engine as biz_engine,
    make_session_factory as biz_factory,
)
from src.business.scheduling import SchedulingProposer
from src.contracts import TrustedContext
from src.contracts.enums import Role
from src.persistence.seed import SYN


#: 固定样本：三个课次，覆盖「可换档解决」「检修/无档可排」两类。
#: 顺序即偏好：先原安排，再替代时段，最后换设备。
#: 日期取学期首周与末周，与 `generate_semester.py` 的默认数据对齐。
SAMPLE_REQUESTS = [
    {
        # 1) 原安排撞上已占用时段（08:00-10:00 已占），
        #    但同一台设备的 10:00-12:00 空闲 -> 应给出替代安排。
        #    这是「换档即可解决」的正面案例。
        "lesson_key": "L01-shift-to-free-slot",
        "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "08:00", "end": "10:00"},
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "10:00", "end": "12:00"},
        ],
    },
    {
        # 2) 相邻时段：紧接已占区间结束时刻（10:00）开始，
        #    半开区间不重叠 -> 应可安排。验证相邻不算冲突。
        "lesson_key": "L02-adjacent-after-booking",
        "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "12:00", "end": "14:00"},
        ],
    },
    {
        # 3) 整室已被占用（ROOM-C1SYN 08:00-10:00），
        #    其下设备同区间必须判冲突 -> 祖先链传导的反例。
        "lesson_key": "L03-room-blocks-device",
        "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "08:30", "end": "09:30"},
        ],
    },
    {
        # 4) 已占时段且无替代 -> 不可排，原因必须是冲突。
        "lesson_key": "L04-no-alternative",
        "candidates": [
            {"resource_id": "EQ-SYN-BUS-001", "date": "2026-09-07",
             "start": "14:30", "end": "15:30"},
        ],
    },
    {
        # 5) 没有任何候选 -> 无档可排。
        "lesson_key": "L05-no-candidate",
        "candidates": [],
    },
]


def _ctx() -> TrustedContext:
    return TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                       SYN["tenant"], [SYN["class_1"]],
                                       "TRC-SCHED", "REQ-SCHED")


from readonly_guard import guard_output  # noqa: E402 - scripts 不是包


def main() -> int:
    ap = argparse.ArgumentParser(description="设备排程提案（只读）")
    ap.add_argument("--core", required=True, help="核心库路径（只用于确认存在）")
    ap.add_argument("--biz", required=True, help="业务库路径")
    ap.add_argument("--json", default="", help="可选：把完整提案写到 JSON")
    a = ap.parse_args()

    # ---- 只读保护：--json 不得指向任一输入数据库 ----
    # 提案是只读的。若允许把输出写进输入库，一次手滑就会覆盖掉学期数据，
    # 而「只读」的承诺也就成了空话。必须在**写出之前**拒绝。
    if a.json:
        msg = guard_output(a.json, [("core database", a.core),
                                   ("business database", a.biz)])
        if msg:
            print("ERROR: " + msg, flush=True)
            return 2

    if not os.path.exists(a.core):
        print("ERROR: core db not found: " + a.core, flush=True)
        return 2
    if not os.path.exists(a.biz):
        print("ERROR: business db not found: " + a.biz, flush=True)
        return 2

    sf = biz_factory(biz_engine("sqlite:///" + a.biz.replace(chr(92), "/")))
    proposer = SchedulingProposer(ResourceTreeService(sf))
    proposal = proposer.propose(_ctx(), SAMPLE_REQUESTS)

    print(json.dumps({
        "contract_version": proposal["contract_version"],
        "readonly": proposal["readonly"],
        "summary": proposal["summary"],
    }, ensure_ascii=False, indent=2))

    print()
    for p in proposal["placed"]:
        print("[可安排] %-26s -> %s %s %s-%s"
              % (p["lesson_key"], p["resource_id"], p["date"],
                 p["start"], p["end"]))
    for u in proposal["unplaced"]:
        print("[不可排] %-26s -> %s（%s）"
              % (u["lesson_key"], u["reason"], u["reason_text"]))

    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(proposal, fh, ensure_ascii=False, indent=2)
        print()
        print("proposal -> " + a.json)

    # 退出码：能给出提案就 0。不可排的课次是**正常结论**，不是失败。
    return 0


if __name__ == "__main__":
    sys.exit(main())
