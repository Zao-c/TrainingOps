# src/mcp_server — 薄层 MCP Server（T1 / 子任务 A）

## 这是什么

把 TrainingOps 已有的四个业务能力，以 **MCP（Model Context Protocol）** 标准形态
暴露给外部 Agent：`search_courseware` / `lookup_manual_troubleshoot` /
`query_workstation_slots` / `propose_equipment_booking`。

一句话定位：**协议适配层**。业务能力全部来自既有服务，这里一行 SQL 都没有。

## 为什么不是 `from fastmcp import FastMCP`

官方 `fastmcp` / `mcp` 包要求 **Python >= 3.10**，本项目 venv 固定在 **3.9.13**，
且本机**完全断网**（PyPI / 镜像 / 代理全不可达），`requirements.txt` 也明令不得
新增依赖。所以这里**自持协议层**：自己实现 JSON-RPC 2.0 + MCP 语义
（`initialize` / `tools/list` / `tools/call` / `ping`），但保留与官方一致的
**装饰器式注册体验**，使日后升级是机械替换而非重写。

## 文件结构

| 文件 | 职责 |
| --- | --- |
| `schemas.py` | 四个工具的 JSON Schema 声明（`additionalProperties=false`） |
| `server.py`  | JSON-RPC 2.0 协议层 + 装饰器注册 + `dispatch()` + `serve_stdio()` |
| `tools.py`   | 四个工具的薄层实现（只转调既有服务） |
| `__init__.py`| `build_server()` 装配入口 |

## 用法

```python
from src.mcp_server import build_server

mcp = build_server(
    session_factory=session_factory,        # src.business 的 sessionmaker
    resolver=lambda token: trusted_ctx,     # 服务端身份注入（唯一通道）
)

# 进程内直接打协议层（测试/嵌入用）
resp = mcp.handle_request(
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
     "params": {"name": "search_courseware",
                "arguments": {"query": "轨迹规划", "class_id": "C1-SYN",
                              "lesson_id": "TV-SYN-001"}}},
    ctx,
)

# 或走 stdio（MCP 客户端拉起子进程的形态）
mcp.serve_stdio()
```

默认 `rag_factory` 是 **100% 合成语料**（`build_syn_index()`），零磁盘 I/O、
零网络、可复现。接真实资产库时把 `rag_factory` 换成
`src.rag.library_service.RealLibraryRAGService` 即可 —— 两者是鸭子类型
（`search` / `verify_citations` 同名同签名），本包不需要任何分支。

> 真实库 `assets/real/library.db` 是 160MB 机构资产，T0 已标记 integration-only；
> 单元测试不该依赖它。

## 换成官方 fastmcp 的机械替换点

联网 + Python 升到 3.10 之后，替换成本集中在**三个位置**，业务代码一行不用动：

### 替换点 1：协议层整体替换（`server.py`）

`server.py` 是唯一自持协议的文件。里面的 `dispatch / handle_request /
serve_stdio / `_rpc_error` 全部由官方包提供，整文件可删除。**保留的只有**
`TrainingOpsMCPServer.tool()` 这个装饰器签名，因为它决定了下面第 2 点的写法。

### 替换点 2：装饰器注册（`__init__.py::build_server`）

```python
# 现在（本项目）
mcp = TrainingOpsMCPServer(bundle=bundle, resolver=resolver)
mcp.tool(name=name, description=schema["description"],
         input_schema=schema["inputSchema"])(_wrap(name))

# 换成官方后（签名同构，逐行照搬）
from fastmcp import FastMCP
mcp = FastMCP(name="trainingops-mcp")
mcp.add_tool(fn=_wrap(name), name=name, description=schema["description"])
```

关键不变式：**工具函数签名始终是 `fn(ctx, args) -> dict`**，四个实现放在
`tools.py` 里，与协议层零耦合。官方包的 `@mcp.tool` 也能直接套用同一个
`_wrap(name)` 产物，只是用 `ctx` 换取自 `Context` 对象。

### 替换点 3：stdio 循环（`serve_stdio`）

```python
# 现在
mcp.serve_stdio()

# 换成官方后
mcp.run(transport="stdio")
```

`schemas.py`、`tools.py`、`__init__.py` 的装配逻辑**不需要改**：
JSON Schema 是 MCP 标准字段，官方包原样接受。

## 红线（与 `docs/T1-SHARED-CONTRACT.md` 一致）

1. **身份只能服务端注入**：`TrustedContext` 由 `resolver` 回调给出；
   工具参数里出现 `IDENTITY_FIELDS`（`user_id/role/tenant_id/class_scope_ids/
   `trace_id/request_id`）任一项 → 直接 `FAIL_AUTHZ`，不进入业务函数。
2. **跨班必须显式失败**：`FAIL_AUTHZ`，绝不静默过滤成空结果或 404。
3. **提案零写入**：`propose_equipment_booking` 只调 `list_slots`（只读），
   返回 `pending_teacher_confirmation` 的内存提案；
   **绝不调用** `BookingService.create_booking`。写入必须走
   「提案 → 教师显式确认 → 写审计」。
4. **student_reported ≠ teacher_verified**：提案的 `verification_state`
   固定为 `student_reported`，学生自报永远不能变成已核验。
5. **不虚构来源**：RAG 无命中时返回 `resolved=false` + 空 citations +
   一句「无已授权依据，不虚构来源」，绝不用元数据冒充正文或页码。

## 错误码约定

| 情况 | JSON-RPC code | 说明 |
| --- | --- | --- |
| JSON 解析失败 | `-32700` | `handle_line` 层面 |
| 请求结构非法 | `-32600` | 非对象 / 缺 `jsonrpc` / 缺 `method` |
| 未知方法 | `-32601` | 例如 `resources/list` |
| 参数非法 | `-32602` | 未知工具、`arguments` 非对象 |
| 内部异常 | `-32603` | 栈只进 stderr，绝不混入 stdout |
| 业务错误 | `-32000` | `data.fail_code` **原样透传** `FailCode` |

`-32000` 的 `data.fail_code` 是线上契约的判定依据：

```json
{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"...",
 "data":{"fail_code":"FAIL_AUTHZ","detail":{...}}}}
```

## 测试

```bash
cd d:/work/AI-Development/TrainingOps/var/product-integration
"./../.venv/Scripts/python.exe" -m pytest tests/unit/test_t1_fastmcp_server.py -q
```

34 条断言全部走 `handle_request` / `dispatch` / `serve_stdio`（不是直接调内部函数），
覆盖：schema 合法性、四工具正常调用、跨班 `FAIL_AUTHZ`、提案前后三类表行数不变、
身份注入拒绝、`-32601` / `-32700` 协议错误、stdio 只输出 JSON 行。

