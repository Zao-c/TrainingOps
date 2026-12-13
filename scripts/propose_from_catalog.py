# -*- coding: utf-8 -*-
"""阶段 4：从外部资产目录生成排程提案（只读）。

流程：
  资产目录（外部编号）-> 映射到内部资源 -> 现有排程规则判定 -> 提案

两路输出：
  placed/unplaced —— 映射成功的候选交给正式规则后的结论；
  rejected        —— 未映射 / 停用 / 检修的资产，带独立原因。

只读：不创建预约、不写台账。目录缺失或不可读时**明确失败**，
不输出看似完整的安排。

用法：
    python scripts/propose_from_catalog.py --core <core.db> --biz <db> \
        [--catalog <catalog.json>] [--json <输出>]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 同目录的只读保护模块：scripts 不是包，按目录加入 path 才能 import。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.business import (
    ResourceTreeService, make_engine as biz_engine,
    make_session_factory as biz_factory,
)
from readonly_guard import guard_output  # noqa: E402 - scripts 不是包

from src.business.asset_catalog import AssetCatalogAdapter
from src.business.scheduling import SchedulingProposer
from src.contracts import TrustedContext
from src.contracts.enums import Role
from src.persistence.seed import SYN


#: 固定样本：用外部资产编号表达，覆盖映射成功/未映射/停用/检修/越权。
#: 顺序即偏好；日期取学期首周，与 generate_semester.py 的默认数据对齐。
SAMPLE_PLAN = [
    {
        # 已映射可用 -> 应形成合法提案
        "lesson_key": "P01-mapped-active",
        "asset_ids": ["AST-SYN-0001"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00",
    },
    {
        # 已映射但停用 -> 不得形成提案，原因是 asset_retired
        "lesson_key": "P02-retired",
        "asset_ids": ["AST-SYN-0004"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00",
    },
    {
        # 已映射但检修中 -> asset_in_maintenance
        "lesson_key": "P03-maintenance",
        "asset_ids": ["AST-SYN-0005"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00",
    },
    {
        # 未映射 -> asset_unmapped
        "lesson_key": "P04-unmapped",
        "asset_ids": ["AST-SYN-0006"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00",
    },
    {
        # 台账里没有 -> asset_missing
        "lesson_key": "P05-unknown-asset",
        "asset_ids": ["AST-SYN-9999"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00",
    },
    {
        # 映射到别班资源 -> 正式规则应拒绝（not_authorized）
        "lesson_key": "P06-other-class",
        "asset_ids": ["AST-SYN-0007"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00",
    },
    {
        # 同一房间两台独立设备 -> 都应可排（兄弟资源互不影响）
        "lesson_key": "P07-sibling-a",
        "asset_ids": ["AST-SYN-0001"],
        "date": "2027-07-01", "start": "10:00", "end": "12:00",
    },
    {
        "lesson_key": "P07-sibling-b",
        "asset_ids": ["AST-SYN-0002"],
        "date": "2027-07-01", "start": "10:00", "end": "12:00",
    },
]


def _ctx() -> TrustedContext:
    return TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                       SYN["tenant"], [SYN["class_1"]],
                                       "TRC-ASSET", "REQ-ASSET")


def main() -> int:
    ap = argparse.ArgumentParser(description="从资产目录生成排程提案（只读）")
    ap.add_argument("--core", required=True)
    ap.add_argument("--biz", required=True)
    ap.add_argument("--catalog", default="",
                    help="资产目录 JSON；省略时用内置合成样例")
    ap.add_argument("--json", default="")
    a = ap.parse_args()

    # ---- 只读保护：--json 不得指向任一输入文件 ----
    # 复用共享模块的文件身份判断（realpath + samefile），因此同路径、
    # `..` 绕路、硬链接、SQLite 附属文件都会被挡住。
    # **目录文件也算输入**：把提案写回台账同样会破坏只读承诺。
    if a.json:
        protected = [("core database", a.core), ("business database", a.biz)]
        if a.catalog:
            protected.append(("asset catalog", a.catalog))
        msg = guard_output(a.json, protected)
        if msg:
            print("ERROR: " + msg, flush=True)
            return 2

    if not os.path.exists(a.core):
        print("ERROR: core db not found: " + a.core, flush=True)
        return 2
    if not os.path.exists(a.biz):
        print("ERROR: business db not found: " + a.biz, flush=True)
        return 2

    adapter = (AssetCatalogAdapter.load(a.catalog) if a.catalog
               else AssetCatalogAdapter())
    # 目录缺失/不可读：**明确失败**，不输出看似完整的安排。
    cat_error = (adapter.catalog or {}).get("error")
    if cat_error:
        print(json.dumps({"ok": False, "error": cat_error,
                          "path": (adapter.catalog or {}).get("path"),
                          "note": "资产目录不可用，未生成任何提案"},
                         ensure_ascii=False, indent=2))
        return 2

    built = adapter.build_requests(SAMPLE_PLAN)

    sf = biz_factory(biz_engine("sqlite:///" + a.biz.replace(chr(92), "/")))
    proposer = SchedulingProposer(ResourceTreeService(sf))
    proposal = proposer.propose(_ctx(), built["requests"])

    # 映射阶段就失败的课次，排程那边只看到「没有候选」，会报 no_candidate。
    # 那对教师没有信息量：真正原因是资产停用/未映射/台账没有。
    # 这里用映射原因覆盖，并保留资产编号，让结论能追回账目。
    rej_by_lesson: Dict[str, List[Dict[str, Any]]] = {}
    for r in built["rejected"]:
        rej_by_lesson.setdefault(r["lesson_key"], []).append(r)
    # 资产编号 -> 目录条目，用于给「被正式规则拒绝」的候选补回来源。
    asset_index = {str(a.get("asset_id")).strip(): a
                   for a in ((adapter.catalog or {}).get("assets") or [])
                   if isinstance(a, dict)}

    for u in proposal["unplaced"]:
        rejs = rej_by_lesson.get(u["lesson_key"]) or []
        if u.get("reason") == "no_candidate" and rejs:
            first = rejs[0]
            u["reason"] = first["reason"]
            u["reason_text"] = first["reason_text"]
            u["asset_id"] = first["asset_id"]
            u["asset_ids"] = [x["asset_id"] for x in rejs]
            continue
        # 即便原因来自正式规则（冲突/越权），也要能从结论回查台账：
        # 用 tried 里第一条带来源的候选补上顶层追溯字段。
        if u.get("asset_id"):
            continue
        for t in (u.get("tried") or []):
            aid = t.get("asset_id")
            if not aid:
                continue
            u["asset_id"] = aid
            u["asset_source"] = t.get("asset_source")
            entry = asset_index.get(str(aid)) or {}
            u["asset_class_id"] = entry.get("class_id", "")
            break
        tried_ids = [t.get("asset_id") for t in (u.get("tried") or [])
                     if t.get("asset_id")]
        if tried_ids:
            u["asset_ids"] = tried_ids

    out = {
        "ok": True,
        "contract_version": proposal["contract_version"],
        "readonly": True,
        "catalog": built["catalog"],
        "summary": {
            "plan_items": len(SAMPLE_PLAN),
            "rejected_at_mapping": built["rejected_count"],
            **proposal["summary"],
        },
        "placed": proposal["placed"],
        "unplaced": proposal["unplaced"],
        "rejected": built["rejected"],
        "note": ("提案只读：未创建任何预约，也未修改台账。"
                 "映射失败的资产在 rejected 中单独列出。"),
    }

    print(json.dumps(out["summary"], ensure_ascii=False, indent=2))
    print()
    for p in out["placed"]:
        print("[可安排] %-22s -> %s %s %s-%s"
              % (p["lesson_key"], p["resource_id"], p["date"],
                 p["start"], p["end"]))
    for u in out["unplaced"]:
        print("[不可排] %-22s -> %s（%s）"
              % (u["lesson_key"], u["reason"], u["reason_text"]))
    for r in out["rejected"]:
        print("[映射拒绝] %-20s %-14s -> %s"
              % (r["lesson_key"], r["asset_id"], r["reason"]))

    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print()
        print("proposal -> " + a.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
