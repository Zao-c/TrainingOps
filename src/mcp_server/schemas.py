# -*- coding: utf-8 -*-
"""MCP 工具 Schema 契约（T1 / 子任务 A）。

为什么是手写 dict 而不是 pydantic 模型
--------------------------------------
1. MCP 协议对外要的就是 **JSON Schema**（`tools/list` 返回的 inputSchema 必须是
   一个 JSON 对象）；pydantic v2 的 `model_json_schema()` 会把 `$defs/$ref` 拆
   出去，客户端（尤其轻量 LLM 客户端）不一定能解析组合 schema。这里直接写
   「扁平、无 $ref、required 显式列出」的 schema，可被任意客户端一次性读懂。
2. 本机 Python 3.9 且**没有 jsonschema 包**，运行时校验不能依赖第三方校验器。
   因此 Schema 只是**对外声明**，真正的入参校验在 server.py 里逐字段做；
   两者必须一致 —— 测试里专门有断言把「声明」与「行为」对齐，避免漂移。

additionalProperties=false 的含义（不是装饰）
--------------------------------------------
它是身份注入红线的第一道闸：调用方多塞 `user_id` / `role` 这类字段时，
合规客户端会在本地就被 schema 挡住；即使客户端不校验，server 层仍会
显式拒绝并返回 fail_code（双层，任一层都不依赖对方）。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List

from src.contracts.identity import IDENTITY_FIELDS


def _schema(properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    """拼一个扁平 schema：显式 required + additionalProperties=false。

    刻意不生成 oneOf/anyOf/$ref：目标客户端是 LLM 的工具调用层，
    组合 schema 的可解析性远低于扁平对象，复杂度换来的表达力这里用不上。
    """
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


#: 身份字段绝不允许出现在工具入参里（与 src.contracts.identity 同源，不复制字面量）。
FORBIDDEN_INPUT_FIELDS = IDENTITY_FIELDS


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "search_courseware",
        "description": (
            "只读检索当前班级已授权的课件片段。返回带文档标题与页码/位置定位的引用，"
            "每条引用都可回查；无已授权依据时返回 resolved=false，绝不编造来源。"
        ),
        "inputSchema": _schema(
            {
                "query": {"type": "string", "minLength": 1,
                          "description": "自然语言检索问题（学生原话即可）"},
                "class_id": {"type": "string", "minLength": 1,
                             "description": "班级编号；必须在服务端注入的班级作用域内"},
                "lesson_id": {"type": "string", "minLength": 1,
                              "description": "课次/任务版本编号（task_version_id）"},
            },
            ["query", "class_id", "lesson_id"],
        ),
    },
    {
        "name": "lookup_manual_troubleshoot",
        "description": (
            "只读查询设备排障手册。按症状/机型/报警码检索已授权的安全资料，"
            "返回分步排查建议、安全提示与出处页码。本工具绝不驱动真实设备、"
            "绝不自动判定设备安全；安全提示只是文字提醒。"
        ),
        "inputSchema": _schema(
            {
                "symptom": {"type": "string", "minLength": 1,
                            "description": "故障现象描述，例如「上电后示教器无显示」"},
                "device_model": {"type": "string",
                                 "description": "设备型号（可留空，留空则不做机型过滤）"},
                "alarm_code": {"type": "string",
                               "description": "报警码（可留空，留空则不做报警码过滤）"},
            },
            ["symptom", "device_model", "alarm_code"],
        ),
    },
    {
        "name": "query_workstation_slots",
        "description": (
            "只读查询某设备某日的可用时段。设备不属于当前班级时返回 FAIL_AUTHZ"
            "（显式拒绝，不静默返回空列表）。"
        ),
        "inputSchema": _schema(
            {
                "class_id": {"type": "string", "minLength": 1,
                             "description": "班级编号；必须在服务端注入的班级作用域内"},
                "date": {"type": "string",
                         "description": "日期 YYYY-MM-DD；留空表示不限日期"},
                "device_id": {"type": "string", "minLength": 1,
                              "description": "模拟设备编号（合成数据，非真实设备台账）"},
            },
            ["class_id", "date", "device_id"],
        ),
    },
    {
        "name": "propose_equipment_booking",
        "description": (
            "提交设备预约**提案**，不写任何业务表。返回 proposal_id 与待确认摘要，"
            "状态固定为 pending_teacher_confirmation。必须由教师显式确认后才会真正"
            "创建预约——写入路径不在本工具内。"
        ),
        "inputSchema": _schema(
            {
                "student_scope": {"type": "string", "minLength": 1,
                                  "description": "学生所属班级编号（仅用于资格校验，不构成身份）"},
                "device_id": {"type": "string", "minLength": 1,
                              "description": "模拟设备编号"},
                "slot_id": {"type": "string", "minLength": 1,
                            "description": "时段编号，来自 query_workstation_slots 的返回"},
                "reason": {"type": "string",
                           "description": "申请理由（可留空）"},
            },
            ["student_scope", "device_id", "slot_id", "reason"],
        ),
    },
]

#: 工具名 -> schema，供 server 与测试共用（避免两处各写一份导致口径漂移）。
TOOL_SCHEMA_MAP: Dict[str, Dict[str, Any]] = {s["name"]: s for s in TOOL_SCHEMAS}

TOOL_NAMES: List[str] = [s["name"] for s in TOOL_SCHEMAS]


def list_tool_schemas() -> List[Dict[str, Any]]:
    """返回 tools/list 的 tools 数组。

    每次深拷贝：tools/list 是只读协议响应，但调用方（测试/客户端）可能就地
    改它；共享常量被改坏后下一次响应会静默变化，这类 bug 极难定位。
    """
    return [copy.deepcopy(s) for s in TOOL_SCHEMAS]

