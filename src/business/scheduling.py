# -*- coding: utf-8 -*-
"""阶段 4：设备排程提案（只读）。

业务问题
--------
教师手里有一批待排课次，需要把它们放进设备和时段。手工排的难点不是
「填进去」，而是**知道为什么填不进去**：某个时段被占了、设备在检修、
还是这个班根本没授权这台设备。

本模块因此只做一件事：**给定候选，逐个用正式规则校验，输出可行安排
与不可行原因**。它不写库——排程是提案，最终由教师审核后走正式预约入口。

为什么必须复用正式规则
----------------------
自己写一套「看起来对」的冲突判断，就会重演「查询说能约、提交被拒」的
老问题。因此所有判定都走 `ResourceTreeService.check_availability`——
它与 `create_resource_booking` 共用同一个 `block_reason`：
  1. 资源及其祖先链的维修状态 -> resource_in_maintenance
  2. 目录里同资源同日被封锁的时段 -> resource_in_maintenance
  3. 占用冲突（lineage 判定，含整室/工位/设备传导）-> resource_conflict

判定顺序固定，因此提案给出的理由与正式入口拒绝的理由**逐字一致**。

为什么是贪心而不是最优求解
--------------------------
这一片只需要「能给出替代安排、并说清为什么不行」。贪心按输入顺序为每个
课次找第一个可行候选，结果**可复现**、可解释，也便于逐条断言。
真正的全局最优（多目标、跨周、教师可用时段）属于后续切片，
本模块不假装自己解决了它。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from src.contracts import ContractError, FailCode, TrustedContext

#: 提案契约版本。
SCHEDULING_CONTRACT_VERSION = "scheduling-proposal-v1"

#: 不可行原因 -> 人话。与正式入口的 reason_code 一一对应。
REASON_TEXT = {
    "resource_in_maintenance": "设备处于检修或该时段被目录封锁",
    "resource_conflict": "该时段已被占用",
    "batch_conflict": "本批较早的课次已选用该资源时段",
    "resource_not_found": "设备不存在",
    "not_authorized": "该设备不属于本班或未被授权",
    "no_candidate": "没有提供候选设备或时段",
    "all_candidates_failed": "所有候选设备与时段都不可行",
}

ASSET_TRACE_FIELDS = ("asset_id", "asset_source")


def _reason_text(reason: str) -> str:
    return REASON_TEXT.get(reason, reason or "未知原因")


class SchedulingProposer:
    """排程提案：只读校验，不写库。

    输入是一批待排课次，每个课次带候选设备与候选时段。
    输出每个课次的结论：安排在哪，或为什么排不进去。
    """

    def __init__(self, resource_tree):
        self.tree = resource_tree

    # ------------------------------------------------------------------
    def propose(self, ctx: TrustedContext, requests: List[Dict[str, Any]],
                ) -> Dict[str, Any]:
        """为每个待排课次给出结论。

        `requests` 每项：
          lesson_key     : 课次标识（调用方自己定义，原样回传）
          candidates     : [{resource_id, date, start, end}, ...]

        为什么按候选顺序逐个试：候选顺序就是调用方的偏好（先本班设备、
        再相邻工位、最后换时段）。打乱它等于替教师做决定。
        """
        if not isinstance(requests, list):
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "requests must be a list")
        placed: List[Dict[str, Any]] = []
        unplaced: List[Dict[str, Any]] = []
        # 批内临时占用：同一批里前面刚选中的安排，必须参与后面的冲突判定。
        # 否则两节课会同时选中同一台设备的同一档——提案看起来每一条都合法，
        # 合在一起却根本排不进去。这些占用**只存在于内存**，绝不写库。
        claimed: List[Dict[str, Any]] = []

        for item in requests:
            key = str((item or {}).get("lesson_key") or "")
            candidates = list((item or {}).get("candidates") or [])
            if not candidates:
                unplaced.append({
                    "lesson_key": key,
                    "reason": "no_candidate",
                    "reason_text": _reason_text("no_candidate"),
                    "tried": [],
                })
                continue

            tried: List[Dict[str, Any]] = []
            chosen: Optional[Dict[str, Any]] = None
            for cand in candidates:
                verdict = self._check(ctx, cand)
                if verdict["available"]:
                    # 库里可用还不够：还要避开本批已经选中的档期。
                    blocker = self._batch_blocker(cand, claimed)
                    if blocker is not None:
                        verdict = {**verdict, "available": False,
                                   "reason": "batch_conflict",
                                   "blocked_by": blocker["lesson_key"],
                                   "blocked_by_resource": blocker["resource_id"],
                                   "blocked_by_interval": blocker["interval"]}
                tried.append(verdict)
                if verdict["available"] and chosen is None:
                    chosen = verdict
            if chosen is not None:
                trace = {key: chosen[key] for key in ASSET_TRACE_FIELDS if key in chosen}
                placed.append({
                    "lesson_key": key,
                    "resource_id": chosen["resource_id"],
                    "date": chosen["date"],
                    "start": chosen["start"],
                    "end": chosen["end"],
                    "interval": chosen.get("interval"),
                    "class_id": chosen.get("class_id"),
                    **trace,
                    "tried": tried,
                    "note": "提案，未写库；需教师审核后走正式预约入口",
                })
                # 记入批内占用，供后续课次避让。
                claimed.append({
                    "lesson_key": key,
                    "resource_id": chosen["resource_id"],
                    "date": chosen["date"],
                    "start": chosen["start"],
                    "end": chosen["end"],
                    "interval": chosen.get("interval"),
                })
            else:
                # 不可行时给出**最有信息量**的原因：优先维修（那是环境事实），
                # 其次冲突。多个候选都失败时，取第一条失败原因作为主因。
                reasons = [t["reason"] for t in tried if t.get("reason")]
                main = reasons[0] if reasons else "all_candidates_failed"
                unplaced.append({
                    "lesson_key": key,
                    "reason": main,
                    "reason_text": _reason_text(main),
                    "tried": tried,
                })

        return {
            "ok": True,
            "contract_version": SCHEDULING_CONTRACT_VERSION,
            "readonly": True,
            "summary": {
                "requested": len(requests),
                "placed": len(placed),
                "unplaced": len(unplaced),
            },
            "placed": placed,
            "unplaced": unplaced,
            "note": ("本提案只读：不创建任何预约。教师审核后由正式预约入口落库。"),
        }

    # ------------------------------------------------------------------
    def _batch_blocker(self, cand: Dict[str, Any],
                       claimed: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """本批已选档期里，是否有与 cand 冲突的那一条。

        判定必须与正式规则同口径，否则提案内部会自相矛盾：
          * **日期规范化**：`2026-9-7` 与 `2026-09-07` 是同一天；
          * **半开区间**：`[start, end)`，10:00-12:00 与 12:00-14:00 不冲突；
          * **资源层级**：整室被占 -> 其下工位/设备都不可用；兄弟设备互不影响。

        层级判定需要祖先链，因此读一次资源树索引（只读）。
        """
        from .resource_tree import (
            ResourceTreeService, hhmm_to_min, normalize_date, overlap,
        )
        ancestors = ResourceTreeService.ancestors
        day = normalize_date(str((cand or {}).get("date") or ""))
        try:
            s_start = hhmm_to_min(str((cand or {}).get("start") or ""))
            s_end = hhmm_to_min(str((cand or {}).get("end") or ""))
        except Exception:  # noqa: BLE001 - 非法时间由 check_availability 先报
            return None
        rid = str((cand or {}).get("resource_id") or "")

        # 资源树索引：用于把「设备」与「整室」放到同一条祖先链上比较。
        with self.tree.Session() as s:
            index = ResourceTreeService._build_index(ResourceTreeService._rows(s))
            my_chain = set(ancestors(rid, index)) if rid in index else {rid}

        for c in claimed:
            if normalize_date(str(c.get("date") or "")) != day:
                # 不同日期互不相干——同一时段在别的日子当然可以各排一次。
                continue
            other = str(c.get("resource_id") or "")
            other_chain = set(ancestors(other, index)) if other in index else {other}
            # 与 conflicting_bookings 同一条 lineage 规则：任一方在对方链上。
            if other not in my_chain and rid not in other_chain:
                continue
            o_start = c.get("interval")[0] if c.get("interval") else \
                hhmm_to_min(str(c.get("start") or ""))
            o_end = c.get("interval")[1] if c.get("interval") else \
                hhmm_to_min(str(c.get("end") or ""))
            if overlap(s_start, s_end, o_start, o_end):
                return c
        return None

    # ------------------------------------------------------------------
    def _check(self, ctx: TrustedContext, cand: Dict[str, Any]) -> Dict[str, Any]:
        """用正式规则校验一个候选；把异常归一成「不可行 + 原因」。

        关键：**不吞掉权限错误**。设备不属于本班时，正式入口会抛
        FAIL_AUTHZ；这里把它记成 not_authorized 并如实回报，
        而不是当成「没有候选」——那会让教师以为设备坏了或没空。
        """
        resource_id = str((cand or {}).get("resource_id") or "")
        date = str((cand or {}).get("date") or "")
        start = str((cand or {}).get("start") or "")
        end = str((cand or {}).get("end") or "")
        # 资产来源独立于排程判定和冲突字段。
        trace = {key: cand[key] for key in ASSET_TRACE_FIELDS if key in (cand or {})}
        base = {"resource_id": resource_id, "date": date,
                "start": start, "end": end, **trace}
        if not resource_id or not date or not start or not end:
            return {**base, "available": False, "reason": "no_candidate"}
        try:
            out = self.tree.check_availability(ctx, resource_id, date, start, end)
        except ContractError as exc:
            reason = ("not_authorized"
                      if exc.fail_code == FailCode.FAIL_AUTHZ else
                      "resource_not_found"
                      if exc.fail_code == FailCode.FAIL_NOT_FOUND else
                      exc.fail_code.value)
            return {**base, "available": False, "reason": reason,
                    "detail": str(exc.message or "")[:160]}
        if out.get("available"):
            return {**base, "available": True, "reason": "available",
                    "interval": out.get("interval"),
                    "class_id": out.get("class_id")}
        return {**base, "available": False,
                "reason": out.get("reason") or "all_candidates_failed",
                "conflict_with": out.get("conflict_with"),
                "conflict_interval": out.get("conflict_interval"),
                "resource_status": out.get("resource_status")}
