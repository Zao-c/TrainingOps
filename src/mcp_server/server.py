# -*- coding: utf-8 -*-
"""TrainingOps MCP Server（薄层 / 本地替代实现）。

为什么不用官方 fastmcp 包
--------------------------
官方 fastmcp / mcp 包要求 Python >= 3.10，而本项目 venv 固定在 3.9.13 且**断网**，
装不上；requirements.txt 也明令不得新增依赖。所以这里用**协议自持**的方式实现：
自己实现 JSON-RPC 2.0 + MCP 语义（initialize / tools/list / tools/call / ping），
只保留与官方 fastmcp 一致的**装饰器式注册体验**（`@mcp.tool(name=...)`），
使日后联网升级到官方包时是机械替换而非重写。替换点见 README.md。

薄层纪律（红线）
----------------
本模块**只做协议适配与参数校验**：业务能力一律转调既有服务
（src.rag / src.business.booking_slots / src.agent.safety_screen）。
这里不写 SQL、不做班级权限推导 —— 权限判定必须留在服务层（`require_class`），
否则同一份规则会出现第二个实现，早晚与写路径分叉。

身份红线
--------
TrustedContext 只能由服务端注入（session token -> ctx 的 resolver 回调）。
工具参数里出现 IDENTITY_FIELDS 任一项就**直接拒绝**，不进入业务函数；
这一层与 schemas 的 additionalProperties=false 互为冗余，任一层单独失效都不致命。
"""
from __future__ import annotations

import json
import sys
import traceback
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError, assert_no_identity_fields
from src.contracts.identity import IDENTITY_FIELDS, TrustedContext

from .schemas import list_tool_schemas

# ---------------------------------------------------------------- #
# 协议常量
# ---------------------------------------------------------------- #

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "trainingops-mcp"
SERVER_VERSION = "1.0.0"

#: JSON-RPC 2.0 标准错误码。
CODE_PARSE_ERROR = -32700
CODE_INVALID_REQUEST = -32600
CODE_METHOD_NOT_FOUND = -32601
CODE_INVALID_PARAMS = -32602
CODE_INTERNAL_ERROR = -32603
#: 业务错误码：MCP 未占用该区间，这里沿用 JSON-RPC 的 "server error" 保留段。
CODE_BUSINESS_ERROR = -32000


def _rpc_error(rpc_id: Any, code: int, message: str,
               data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造 JSON-RPC 2.0 错误响应（data 只在有内容时出现，保持报文干净）。"""
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


def _rpc_result(rpc_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


class TrainingOpsMCPServer:
    """MCP 协议层 + 工具注册表。

    用法与官方 fastmcp 一致::

        mcp = TrainingOpsMCPServer(bundle=...)

        @mcp.tool(name="search_courseware", description="...")
        def search_courseware(ctx, args):
            ...

    设计取舍：装饰器只**登记**（名字 -> 函数 + schema），不参与运行时调度；
    调度一律走 `dispatch()` 这个纯函数（method, params, ctx）-> dict，
    好处是测试可以直接打协议层而不必起子进程、也不必 mock stdio。
    """

    def __init__(self, bundle: Any = None,
                 resolver: Optional[Callable[[Any], TrustedContext]] = None) -> None:
        self.bundle = bundle
        #: session token / 任意凭据 -> TrustedContext 的服务端回调。
        #: 刻意做成**回调**而不是参数：MCP 客户端永远不持有构造 ctx 的能力。
        self._resolver = resolver
        self._tools: Dict[str, Dict[str, Any]] = {}

    # ---------------- 注册（与 fastmcp 同形） ---------------- #
    def tool(self, name: str, description: str = "",
             input_schema: Optional[Dict[str, Any]] = None) -> Callable:
        """装饰器：把一个 `fn(ctx, args)` 登记成一个 MCP 工具。

        input_schema 缺省时从 schemas.py 的同名条目取，保证「声明」与
        「tools/list 实际返回」永远同源；只有确实需要自定义 schema 时才显式传。
        """
        def _register(fn: Callable) -> Callable:
            schema = input_schema or _default_schema_for(name)
            self._tools[name] = {"fn": fn, "description": description,
                                 "inputSchema": schema}
            return fn
        return _register

    def register_tool(self, name: str, fn: Callable, description: str = "",
                      input_schema: Optional[Dict[str, Any]] = None) -> None:
        """函数式注册（装饰器的等价形式，供批量装配使用）。"""
        self.tool(name, description, input_schema)(fn)

    def tool_names(self) -> List[str]:
        return list(self._tools)

    # ---------------- 身份解析 ---------------- #
    def resolve_context(self, credential: Any) -> TrustedContext:
        """把服务端凭据换成 TrustedContext；没有 resolver 就拒绝。

        fail closed：缺 resolver 等价于「无法确定身份」，绝不能退化成
        「无身份上下文」或某个默认用户 —— 那会把授权闸门变成摆设。
        """
        if self._resolver is None:
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "server has no identity resolver; refusing to run without a TrustedContext")
        ctx = self._resolver(credential)
        if not isinstance(ctx, TrustedContext):
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "identity resolver must return a TrustedContext")
        return ctx

    # ---------------- 协议：分发 ---------------- #
    def dispatch(self, method: str, params: Optional[Dict[str, Any]],
                 ctx: Optional[TrustedContext] = None) -> Dict[str, Any]:
        """纯函数式方法分发，返回 JSON-RPC **响应体**（不含 id，由调用方补）。

        返回值形状固定为 `{"result": ...}` 或 `{"error": {...}}`，
        便于 `handle_request()` 与测试共用同一份语义。
        """
        p = params or {}
        if method == "initialize":
            return {"result": self._initialize_result()}
        if method == "ping":
            return {"result": {}}
        if method == "tools/list":
            return {"result": {"tools": self._tools_list()}}
        if method == "tools/call":
            return self._tools_call(p, ctx)
        return {"error": {"code": CODE_METHOD_NOT_FOUND,
                          "message": "method not found: " + str(method)}}

    def _initialize_result(self) -> Dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "capabilities": {"tools": {"listChanged": False}},
        }

    def _tools_list(self) -> List[Dict[str, Any]]:
        """优先用注册表（可能带自定义 description），缺省回落到 schemas.py 声明。"""
        by_name = {s["name"]: s for s in list_tool_schemas()}
        out: List[Dict[str, Any]] = []
        for name, entry in self._tools.items():
            declared = by_name.get(name, {})
            out.append({
                "name": name,
                "description": entry["description"] or declared.get("description", ""),
                "inputSchema": entry["inputSchema"],
            })
        return out

    def _tools_call(self, params: Dict[str, Any],
                    ctx: Optional[TrustedContext]) -> Dict[str, Any]:
        """tools/call：参数校验 -> 身份红线 -> 业务函数 -> 结果包装。"""
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return {"error": {"code": CODE_INVALID_PARAMS,
                              "message": "tools/call requires a string param `name`"}}
        entry = self._tools.get(name)
        if entry is None:
            return {"error": {"code": CODE_INVALID_PARAMS,
                              "message": "unknown tool: " + name}}
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return {"error": {"code": CODE_INVALID_PARAMS,
                              "message": "tools/call `arguments` must be an object"}}
        # 身份红线：IDENTITY_FIELDS 出现在入参即拒绝（不进入业务函数）。
        leaked = sorted(set(args) & set(IDENTITY_FIELDS))
        if leaked:
            return {"error": {
                "code": CODE_BUSINESS_ERROR,
                "message": "identity fields are server-injected and cannot appear in tool input",
                "data": {"fail_code": FailCode.FAIL_AUTHZ.value,
                         "leaked_identity_fields": leaked}}}
        if ctx is None:
            return {"error": {"code": CODE_BUSINESS_ERROR,
                              "message": "no server-injected TrustedContext",
                              "data": {"fail_code": FailCode.FAIL_AUTHZ.value}}}
        try:
            assert_no_identity_fields(args)
            payload = entry["fn"](ctx, args)
        except ContractError as exc:
            # 业务错误 -> -32000，**fail_code 原样透传**（线上契约靠它判定）。
            return {"error": {"code": CODE_BUSINESS_ERROR,
                              "message": exc.message,
                              "data": {"fail_code": exc.fail_code.value,
                                       "detail": exc.detail}}}
        return {"result": {"content": [{"type": "text",
                                        "text": json.dumps(payload, ensure_ascii=False)}],
                          "isError": False}}

    # ---------------- 协议：报文层 ---------------- #
    def handle_request(self, request: Any, ctx: Optional[TrustedContext] = None) -> Dict[str, Any]:
        """处理一条已解析的 JSON-RPC 请求对象，返回完整响应。"""
        if not isinstance(request, dict):
            return _rpc_error(None, CODE_INVALID_REQUEST,
                              "request must be a JSON object")
        rpc_id = request.get("id")
        if request.get("jsonrpc") != "2.0":
            return _rpc_error(rpc_id, CODE_INVALID_REQUEST,
                              "jsonrpc must be \"2.0\"")
        method = request.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(rpc_id, CODE_INVALID_REQUEST,
                              "method must be a non-empty string")
        params = request.get("params")
        if params is not None and not isinstance(params, dict):
            return _rpc_error(rpc_id, CODE_INVALID_PARAMS,
                              "params must be an object")
        try:
            outcome = self.dispatch(method, params, ctx)
        except Exception:  # noqa: BLE001 - 协议层必须把内部异常关在边界内
            # 内部异常绝不能把 traceback 写进 stdout：那会污染 JSON-RPC 单行流，
            # 客户端会解析失败。详细栈只走 stderr。
            traceback.print_exc(file=sys.stderr)
            return _rpc_error(rpc_id, CODE_INTERNAL_ERROR, "internal error")
        if "error" in outcome:
            return _rpc_error(rpc_id, outcome["error"]["code"],
                              outcome["error"]["message"],
                              outcome["error"].get("data"))
        return _rpc_result(rpc_id, outcome["result"])

    def handle_line(self, line: str, ctx: Optional[TrustedContext] = None) -> Optional[Dict[str, Any]]:
        """处理一行 stdin 文本。解析失败返回 -32700，空行返回 None（不响应）。

        JSON-RPC over stdio 是**行分隔**的：一条消息一行、不含裸换行；
        响应也必须是单行 JSON，因此下面统一用 json.dumps(..., ensure_ascii=False)
        且不 pretty-print。
        """
        if not line or not line.strip():
            return None
        try:
            request = json.loads(line)
        except ValueError:
            return _rpc_error(None, CODE_PARSE_ERROR, "parse error")
        return self.handle_request(request, ctx)

    def serve_stdio(self, stdin=None, stdout=None, credential: Any = None) -> None:
        """阻塞式 stdio 循环：一行请求 -> 一行响应。

        stdout 只允许出现 JSON-RPC 响应：任何日志/装饰性输出都必须走 stderr，
        否则客户端会在第一个非 JSON 行上崩溃。
        """
        stdin = stdin if stdin is not None else sys.stdin
        stdout = stdout if stdout is not None else sys.stdout
        ctx: Optional[TrustedContext] = None
        if credential is not None:
            try:
                ctx = self.resolve_context(credential)
            except ContractError as exc:
                print("[mcp] identity resolution failed: " + exc.message,
                      file=sys.stderr)
                return
        for raw in stdin:
            resp = self.handle_line(raw, ctx)
            if resp is None:
                continue
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


def _default_schema_for(name: str) -> Dict[str, Any]:
    """从 schemas.py 取同名 inputSchema；未知工具返回空对象 schema。

    返回空 schema 而不是抛错：注册一个不在对外清单里的内部工具是合法用法，
    它只是不会出现在 tools/list（清单由 schemas.py 决定对外暴露面）。
    """
    for s in list_tool_schemas():
        if s["name"] == name:
            return s["inputSchema"]
    return {"type": "object", "properties": {}, "additionalProperties": False}

