# -*- coding: utf-8 -*-
"""阶段 4：外部资产目录适配（只读）。

业务问题
--------
学校的设备台账用的是**外部编号**（资产系统里的 `AST-xxxx`），而 TrainingOps
用的是自己的资源 ID（`EQ-SYN-BUS-001` / `ROOM-C1SYN`）。排程要能直接用台账
生成的候选，就必须先把编号对上，并且**对不上时如实说**。

三条硬约束
----------
  1. **只读**：目录是输入，不是数据源。本模块不写库、不改台账。
  2. **可追溯**：每条候选同时保留外部编号、内部资源 ID 与来源，
     这样从一条提案能追回账目上的那一行。
  3. **不猜**：未映射、停用、无权限的资产各有独立原因，绝不合并成
     「没有候选」——那会让教师以为设备坏了或没空。

为什么先用合成目录
------------------
真实资产接口需要授权，且本机不可访问。因此内置一份**明确标注为合成**的
目录样例，字段与状态按常见资产台账设计，并在输出的 source 块里写明
`kind=synthetic_contract_sample` 与真实来源还缺什么。

边界：样例只覆盖排程需要的最小字段集，不代表任何真实院校台账；
全部编号与名称为合成值。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

#: 目录样例版本。改动样例内容必须同时升版本——否则「同一版本对应不同内容」
#: 会让来源追溯失效。
ASSET_CATALOG_VERSION = "asset-catalog-sample/1"

#: 资产状态。`active` 可排；`retired` 停用；`maintenance` 检修中。
STATUS_ACTIVE = "active"
STATUS_RETIRED = "retired"
STATUS_MAINTENANCE = "maintenance"

#: 未映射/不可用的原因 -> 人话。
ASSET_REASON_TEXT = {
    "asset_unmapped": "台账资产未映射到本项目资源",
    "asset_retired": "台账资产已停用",
    "asset_in_maintenance": "台账资产处于检修中",
    "asset_missing": "台账中没有该资产编号",
    "catalog_missing": "资产目录文件不存在",
    "catalog_unreadable": "资产目录无法解析",
}


def _reason_text(reason: str) -> str:
    return ASSET_REASON_TEXT.get(reason, reason or "未知原因")


def sample_catalog() -> Dict[str, Any]:
    """合成资产目录样例：覆盖已映射、未映射、停用、检修四种情况。

    字段设计参照常见资产台账（资产编号 / 名称 / 位置 / 状态 / 归属班级），
    但全部为合成值。`internal_resource_id` 为空表示**台账里没登记映射**，
    不是「映射失败」——两者在输出里会区分开。
    """
    return {
        "version": ASSET_CATALOG_VERSION,
        "kind": "synthetic_contract_sample",
        "note": ("合成样例：资产编号与名称均为虚构，不代表任何真实院校台账。"),
        "assets": [
            # 已映射 + 可用 -> 应能形成合法提案
            {"asset_id": "AST-SYN-0001", "name": "六轴机器人 1 号",
             "location": "C1-SYN 实训室", "class_id": "C1-SYN",
             "status": STATUS_ACTIVE,
             "internal_resource_id": "EQ-SYN-BUS-001"},
            # 已映射 + 可用 -> 同一房间的第二台独立设备（可并行）
            {"asset_id": "AST-SYN-0002", "name": "六轴机器人 2 号",
             "location": "C1-SYN 实训室", "class_id": "C1-SYN",
             "status": STATUS_ACTIVE,
             "internal_resource_id": "EQ-SYN-BUS-002"},
            # 已映射 + 整室 -> 用于验证层级传导
            {"asset_id": "AST-SYN-0003", "name": "C1 实训整室",
             "location": "C1-SYN", "class_id": "C1-SYN",
             "status": STATUS_ACTIVE,
             "internal_resource_id": "ROOM-C1SYN"},
            # 已映射但**停用** -> 不得形成提案
            {"asset_id": "AST-SYN-0004", "name": "退役搬运台",
             "location": "C1-SYN 实训室", "class_id": "C1-SYN",
             "status": STATUS_RETIRED,
             "internal_resource_id": "EQ-SYN-BUS-002"},
            # 已映射但**检修中** -> 不得形成提案
            {"asset_id": "AST-SYN-0005", "name": "检修中的机器人",
             "location": "C1-SYN 实训室", "class_id": "C1-SYN",
             "status": STATUS_MAINTENANCE,
             "internal_resource_id": "EQ-SYN-BUS-001"},
            # **未映射**：台账有这台设备，但没登记对应资源
            {"asset_id": "AST-SYN-0006", "name": "未建档设备",
             "location": "C1-SYN 实训室", "class_id": "C1-SYN",
             "status": STATUS_ACTIVE,
             "internal_resource_id": ""},
            # 映射到**别班**资源 -> 越权，须由正式规则拒绝
            {"asset_id": "AST-SYN-0007", "name": "二班机器人",
             "location": "C2-SYN 实训室", "class_id": "C2-SYN",
             "status": STATUS_ACTIVE,
             "internal_resource_id": "EQ-SYN-BUS-003"},
        ],
    }


def _catalog_problem(data: Any) -> str:
    """返回目录结构问题（空串表示合格）。

    校验到**字段级别**：只知道「assets 是列表」不够——列表里一个字符串就足以
    让后续按字典取值崩掉。这里的立场是：结构不对就整份不可读，
    不跳过坏条目继续跑（跳过会让输出看起来完整，实际少了资产）。
    """
    if not isinstance(data, dict):
        return "top level must be an object"
    assets = data.get("assets")
    if not isinstance(assets, list):
        return "assets must be a list"
    required = ("asset_id", "status")
    seen = set()
    for index, item in enumerate(assets):
        if not isinstance(item, dict):
            return "assets[%d] must be an object, got %s" % (
                index, type(item).__name__)
        for field in required:
            if not isinstance(item.get(field), str):
                return "assets[%d].%s must be a string" % (index, field)
        asset_id = item["asset_id"].strip()
        if not asset_id or asset_id in seen:
            return "assets[%d].asset_id must be nonempty and unique" % index
        seen.add(asset_id)
        internal = item.get("internal_resource_id")
        if internal is not None and not isinstance(internal, str):
            return "assets[%d].internal_resource_id must be a string" % index
        cid = item.get("class_id")
        if cid is not None and not isinstance(cid, str):
            return "assets[%d].class_id must be a string" % index
    return ""


class AssetCatalogAdapter:
    """把外部资产目录映射成本项目资源，并产出排程候选。

    只读：不写库、不改台账。映射失败一律带原因返回，不抛异常——
    目录里有一条脏数据不该让整批排程失败。
    """

    def __init__(self, catalog: Optional[Dict[str, Any]] = None):
        self.catalog = catalog if catalog is not None else sample_catalog()

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str) -> "AssetCatalogAdapter":
        """从 JSON 文件读目录；文件缺失或不可解析时**保留错误**，不静默回退。

        为什么不回退到内置样例：用户给了路径就说明他想用那份目录。
        悄悄换成样例，输出会「看起来完整」但完全不是他要的数据。
        """
        import os
        if not path or not os.path.exists(path):
            return cls({"version": "missing", "kind": "missing",
                        "assets": [], "error": "catalog_missing",
                        "path": str(path or "")})
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return cls({"version": "unreadable", "kind": "unreadable",
                        "assets": [], "error": "catalog_unreadable",
                        "path": str(path), "detail": type(exc).__name__})

        # 顶层结构 + **每条资产**都要校验。
        # 只校验顶层时，`assets` 里混进一个字符串或 null，后面 resolve()
        # 读 a.get(...) 就会抛 AttributeError，CLI 打印回溯并以 1 退出——
        # 那是「程序崩了」，不是「目录不可读」。
        problem = _catalog_problem(data)
        if problem:
            return cls({"version": "unreadable", "kind": "unreadable",
                        "assets": [], "error": "catalog_unreadable",
                        "path": str(path), "detail": problem})
        return cls(data)

    # ------------------------------------------------------------------
    def resolve(self, asset_id: str) -> Dict[str, Any]:
        """把一个外部编号解析成内部资源；失败时给独立原因。"""
        want = str(asset_id or "").strip()
        if not want:
            return {"asset_id": "", "mapped": False,
                    "reason": "asset_missing",
                    "reason_text": _reason_text("asset_missing")}
        for a in (self.catalog.get("assets") or []):
            if str(a.get("asset_id") or "").strip() != want:
                continue
            internal = str(a.get("internal_resource_id") or "").strip()
            status = str(a.get("status") or "").strip()
            base = {"asset_id": want,
                    "asset_name": str(a.get("name") or ""),
                    "asset_status": status,
                    "class_id": str(a.get("class_id") or ""),
                    "internal_resource_id": internal,
                    "source": self.catalog.get("kind") or "unknown"}
            if not internal:
                return {**base, "mapped": False, "reason": "asset_unmapped",
                        "reason_text": _reason_text("asset_unmapped")}
            if status == STATUS_RETIRED:
                return {**base, "mapped": False, "reason": "asset_retired",
                        "reason_text": _reason_text("asset_retired")}
            if status == STATUS_MAINTENANCE:
                return {**base, "mapped": False,
                        "reason": "asset_in_maintenance",
                        "reason_text": _reason_text("asset_in_maintenance")}
            if status != STATUS_ACTIVE:
                # 未知状态同样不猜：宁可拒绝，也不把一个来路不明的状态
                # 当成可用。
                return {**base, "mapped": False, "reason": "asset_unmapped",
                        "reason_text": ("台账状态 %r 无法识别，按不可用处理"
                                         % status)}
            return {**base, "mapped": True, "reason": "ok",
                    "reason_text": ""}
        return {"asset_id": want, "mapped": False,
                "reason": "asset_missing",
                "reason_text": _reason_text("asset_missing")}

    # ------------------------------------------------------------------
    def build_requests(self, plan: List[Dict[str, Any]]) -> Dict[str, Any]:
        """把「课次 + 外部资产编号 + 时段」展开成排程可直接消费的候选。

        `plan` 每项：
          lesson_key : 课次标识
          asset_ids  : 外部资产编号列表（顺序即偏好）
          date/start/end : 时段

        输出分两路：
          requests —— 只含**映射成功**的候选，交给现有排程规则判定；
          rejected —— 映射失败/停用/未映射的资产，带独立原因。

        两路都保留外部编号与内部资源 ID，便于从提案追回账目。
        """
        requests: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []

        for item in plan or []:
            key = str((item or {}).get("lesson_key") or "")
            date = str((item or {}).get("date") or "")
            start = str((item or {}).get("start") or "")
            end = str((item or {}).get("end") or "")
            candidates: List[Dict[str, Any]] = []
            for aid in ((item or {}).get("asset_ids") or []):
                res = self.resolve(str(aid))
                if not res.get("mapped"):
                    rejected.append({"lesson_key": key, **res})
                    continue
                candidates.append({
                    "resource_id": res["internal_resource_id"],
                    "date": date, "start": start, "end": end,
                    # 追溯字段：外部编号 + 来源随候选一起进入提案。
                    "asset_id": res["asset_id"],
                    "asset_source": res.get("source"),
                })
            requests.append({"lesson_key": key, "candidates": candidates})

        return {"requests": requests, "rejected": rejected,
                "catalog": {"version": self.catalog.get("version"),
                             "kind": self.catalog.get("kind"),
                             "error": self.catalog.get("error")},
                "rejected_count": len(rejected)}
