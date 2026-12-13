# -*- coding: utf-8 -*-
"""TrainingOps MCP Server 包（T1 / 子任务 A）。

对外只暴露三样东西：`build_server()` 装配入口、`TrainingOpsMCPServer` 协议层、
`TOOL_SCHEMAS` 工具声明。其余（协议常量、内部辅助）属于实现细节。

为什么默认装配是「合成 RAG」而不是真实库
----------------------------------------
真实库 `assets/real/library.db` 是 160MB 的机构资产，T0 已把它标记为
integration-only（需要显式配置外部依赖才跑）。单元测试与默认启动必须可复现、
零外部依赖，因此默认注入 `build_syn_index()` 的合成索引；生产装配时把
`rag_factory` 换成 `RealLibraryRAGService` 即可 —— 两者是鸭子类型，
本包不需要任何分支判断（这正是既有设计的好处）。
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from src.contracts.identity import TrustedContext

from .schemas import TOOL_SCHEMA_MAP, TOOL_SCHEMAS, TOOL_NAMES, list_tool_schemas
from .server import (CODE_BUSINESS_ERROR, CODE_INTERNAL_ERROR,
                     CODE_INVALID_PARAMS, CODE_INVALID_REQUEST,
                     CODE_METHOD_NOT_FOUND, CODE_PARSE_ERROR,
                     PROTOCOL_VERSION, SERVER_NAME, SERVER_VERSION,
                     TrainingOpsMCPServer)
from .tools import TrainingOpsBundle, TOOL_IMPLS


def default_rag_factory(ctx: TrustedContext) -> Any:
    """默认 RAG：100% 合成语料（无磁盘 I/O、无网络、可复现）。"""
    from src.rag import CourseRAGService, build_syn_index
    return CourseRAGService(build_syn_index(), ctx)


def build_server(session_factory: Any = None,
                 rag_factory: Optional[Callable[[TrustedContext], Any]] = None,
                 resolver: Optional[Callable[[Any], TrustedContext]] = None,
                 task_version_id: str = "") -> TrainingOpsMCPServer:
    """装配一个可用的 MCP server：注册四个工具 + 绑定 bundle 与身份 resolver。

    工具注册走**装饰器**（与官方 fastmcp 同形），函数体只做「取出 bundle 再转调」，
    业务逻辑全部留在 tools.py / 既有服务层。这样换官方包时，装饰器与函数签名
    可以逐行照搬，替换成本只剩协议层（见 README.md 的机械替换点）。
    """
    bundle = TrainingOpsBundle(
        session_factory=session_factory,
        rag_factory=rag_factory or default_rag_factory,
        task_version_id=task_version_id,
    )
    mcp = TrainingOpsMCPServer(bundle=bundle, resolver=resolver)

    def _wrap(name: str) -> Callable:
        impl = TOOL_IMPLS[name]

        def _call(ctx: TrustedContext, args: dict) -> dict:
            return impl(ctx, args, bundle)

        _call.__name__ = name
        return _call

    for schema in TOOL_SCHEMAS:
        name = schema["name"]
        # 逐条注册而不是循环 register：保留「一个工具一处声明」的可读性，
        # 也让 IDE/静态检查能看见每个工具名。
        mcp.tool(name=name, description=schema["description"],
                 input_schema=schema["inputSchema"])(_wrap(name))

    return mcp


__all__ = [
    "build_server", "TrainingOpsMCPServer", "TrainingOpsBundle",
    "TOOL_SCHEMAS", "TOOL_SCHEMA_MAP", "TOOL_NAMES", "list_tool_schemas",
    "default_rag_factory",
    "PROTOCOL_VERSION", "SERVER_NAME", "SERVER_VERSION",
    "CODE_PARSE_ERROR", "CODE_INVALID_REQUEST", "CODE_METHOD_NOT_FOUND",
    "CODE_INVALID_PARAMS", "CODE_INTERNAL_ERROR", "CODE_BUSINESS_ERROR",
]
