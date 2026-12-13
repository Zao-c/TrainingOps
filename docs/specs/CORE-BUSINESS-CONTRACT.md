# V2-CORE-BUSINESS-REBASE 架构契约裁定（Lead）

> 轮次：V2-CORE-BUSINESS-REBASE（回归原始需求，优先机器人实训预约与设备协同）
> 状态：**Lead 裁定，全队遵守**。基线 HEAD `3c74c9f`（D-05 收口）。
> 上游：`docs/specs/contract-dictionary.md` v1.0（Phase 01 冻结契约）、
> `V2 总体方案 V1.0.md`、`docs/01-business-requirements.md`、`docs/PROJECT-SPEC.md`。

---

## 1. 裁定背景

用户要求「停止按 D-01～D-06 交付编号推断产品完成度」，回归最初需求。
原始 5 个方向里「实训资源预约 / 设备维修与状态管理 / 跨业务协同」是 Phase 03 核心。

`docs/specs/contract-dictionary.md` §冻结范围 原文：

> 冻结范围：Phase 01 最小 Agent 闭环（P01-C1 → P01-C4）。后续阶段（RAG 多模态、
> **预约审批**、资产提取、教案生成、模型训练）的契约**另立，不在此处抢先定义**。

因此预约阶段可以建立**自己的阶段契约**，但必须保持 Phase 01 冻结契约逐字不变。

---

## 2. 冻结契约（不得改动，test_contracts.py 有精确计数断言）

| 契约 | 冻结值 | 断言位置 |
|---|---|---|
| `FailCode` | 恰好 10 个值 | `tests/unit/test_contracts.py::test_fail_code_count` |
| `ToolName` | 恰好 5 个（3 只读 + 提案 + 保存） | 同上 `len(ALL_TOOL_NAMES)==5` / `len(READ_ONLY_TOOLS)==3` |
| `READ_ONLY_TOOLS` | 恰好 3 个 | 同上 |
| `AgentState` | 恰好 7 字段 | `src/agent/state.py` / 契约测试 |
| `TrustedContext` | 服务端唯一身份注入点，payload 不得带身份字段 | P01-F11 |
| 唯一授权推导 | `rbac.resolve_class_scope` | ADR-D04-8 |

**结论**：本轮**不新增 ToolName 枚举值、不新增 FailCode 值、不改 AgentState 字段数**。
预约能力不是「往 LangGraph 工具表里塞一个新工具」，而是独立的业务阶段契约。

---

## 3. 「预约信息可由 LangGraph Agent 查询和操作」的落实方式

拆成两件事，边界必须清晰：

### 3.1 查询（允许，只读）
- 预约/设备/时段的**只读查询**通过独立 HTTP 端点暴露（`GET /api/booking/equipment`、
  `GET /api/booking/slots`、`GET /api/booking/list`、`GET /api/booking/detail`）。
- Agent 侧若需要引用预约事实，走 `V2Application` 的服务层只读装配，
  **不新增 ToolName 枚举**，也不放宽 `READ_ONLY_TOOLS`（契约冻结）。
- 模型输出若含预约信息，必须来自服务端只读查询结果，不许模型凭空编造。

### 3.2 操作（写，严格受限）
- 预约的**写操作**（创建/审批/开始/结束/释放/取消/报修/关单）**绝不由模型直接调用**。
- 写路径 = 确定性业务服务（`src/business/booking.py`）+ 服务端身份注入
  （`TrustedContext`）+ 单事务 + `operation_id` 幂等 + 审计同事务 + 必要时人工确认。
- 这与既有「模型只能选只读工具，propose/save 由确定性节点执行」的纪律一致，
  也符合原始方案 `P02-F07`：学生/模型无权停用恢复设备，模型建议不等于正式设备状态。

### 3.3 人机安全边界（真实设备）
- 本轮**只操作合成 / 模拟设备**，不驱动任何真实硬件，不自动判定设备安全。
- 设备停用/恢复必须经教师显式动作（`report_repair` / `close_repair`）。
- 若未来接真实设备，必须先有「批准测试设备 + 急停 + 人工复核 + 权限闸门」独立契约，
  本轮明确 **NOT PERFORMED**，前置条件写进独立安全审查报告。

---

## 4. 跨 bounded context 关联规则

- 预约域（`src/business`）与核心域（`src/persistence`：PublishedLessonTask / TrainingRun）
  **不建跨库外键、不 import `src.persistence`**。
- 关联用**纯字符串镜像**：`BookingRow.task_version_id` / `training_run_id`
  记录核心域 ID，仅作可追溯引用，业务状态仍以各域自己的数据库为准。
- 班级编号统一用 `src/contracts/class_ids.py` 的 canonical / expand，
  写路径 canonical、读路径 expand 兼容旧别名。

---

## 5. 学校规则真实性边界

`docs/01-business-requirements.md` 明确：真实预约流程、审批链、角色、规则
**全部「待人工确认」，本文不虚构学校真实规则**。

因此本轮实现的审批/时段/取消规则一律标注：
> **合成学校规则（SYNTHETIC SCHOOL RULE），非真实校规，仅用于可复现业务链验证。**

不得把合成规则写成「学校规定」，不得作为真实业务上线依据。
真实规则接入是独立前置条件（需教学方书面确认）。

---

## 6. 与 D-01～D-05 成果的关系

- **保留并优先复用**：真实身份认证（D-04）、R-1/R-2 安全整改（D-05）、
  Alembic/真实 PG/CI（D-05）、教师工作台与批量核验（D-03）、
  任务发布/领取/进度（D-01/D-02）、真实教学资料库 RAG。
- 本轮新增能力集中在预约/设备/时段协同，以及审计与追踪矩阵，
  **不重做、不推翻、不降级**既有能力。
- 全量回归必须保持既有 1718 passed / 51 skipped / 0 failed 基线不退化。

---

## 7. 需求追踪矩阵口径（给 Agent A）

每项需求必须关联五类证据：实际源码 / API / 数据库表 / 用户页面 / 端到端测试。
状态四档严格区分：
- **已验收**：有真实 HTTP/数据库/E2E 证据且退出码 0；
- **部分实现**：有代码与单测，但缺真实 HTTP 或真实环境验证；
- **待开发**：仅有规划/候选，无实现；
- **待真实环境验证**：实现存在但缺真实 PG / 真实设备 / 真实校规 / 获授权真实图片 /
  批准测试设备等前置条件（逐项列前置条件，不得标通过）。

**规划文档（Phase 00 讨论稿）不是实现证据**，不得计入「已验收」。
