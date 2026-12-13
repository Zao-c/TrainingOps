# D-03 批量核验契约（BULK REVIEW CONTRACT）

- 任务：V2-D03-TEACHER-WORKBENCH
- 基线：Git master / HEAD 21c094f
- 状态：**冻结 v1**
- 配套：`D-03-DASHBOARD-CONTRACT.md`（统计口径）

---

## 0. 一句话

教师批量核验 = **一批独立的小事务**，不是一个大事务。
一条记录失败，绝不能让另外九条白做；但每一条自己做，都必须是原子的、可审计的、幂等的。

---

## 1. 事务策略（先固定，再写代码）

### 决定：**逐项原子（per-item atomic）**，整批非原子

| 方案 | 语义 | 取舍 |
|---|---|---|
| **整批原子** | 全部成功或全部回滚 | ❌ 否决。教师勾选 20 条里有 1 条已被别人核过，整批回滚会让 19 条合法操作白做，教师无法理解"为什么我点了没反应" |
| **逐项原子**（采用） | 每条 claim 独立事务，成功即提交 | ✅ 一条失败只影响自己；返回值逐条说明结果；教师可以"重试失败项" |

### 必须被测试证明的行为

```text
批次 = [A(合法), B(非法：跨班), C(合法)]
预期：A -> success，B -> permission_denied，C -> success
数据库：task_review_records 新增 2 行（A、C），B 无行无审计
```

测试不得只断言"返回体"，必须**直读数据库**断言行数。

---

## 2. 单条处理流水线（顺序即契约）

```text
 1. 身份校验      ctx.is_teacher() 为假            -> 403 FAIL_AUTHZ（整批直接拒绝，不进循环）
 2. 参数校验      verdict 非法 / comment 超长      -> 400 FAIL_SCHEMA（该条记 failed）
 3. 记录存在      claim_id 查不到                  -> 404 FAIL_NOT_FOUND（该条记 failed）
 4. 班级归属      claim.class_id ∉ ctx.class_scope_ids -> 403（该条记 permission_denied）
 5. 状态校验      claim.status ≠ 'submitted'       -> status_conflict（该条记 status_conflict）
 6. 幂等查重      已存在该 claim 的核验行          -> already_processed（不写行、不写审计）
 7. 写入          核验行 + 审计行，同一事务提交    -> success
```

> 第 5 步为什么在幂等查重之前：一条 **已被核验** 的记录，其 claim.status 可能仍是
> `submitted`（核验不改写 claim）。所以"状态冲突"和"已处理"是两个不同的事实：
> 前者是"这学生还没提交，你没得核"，后者是"你已经核过了"。

---

## 3. 幂等语义（三层）

| 层 | 键 | 语义 | 返回 |
|---|---|---|---|
| **业务层** | `UNIQUE(claim_id)` | 同一份提交只允许一条核验结论 | 第二次返回 `already_processed`，**不新增行** |
| **请求层** | `UNIQUE(operation_id)` | 同一批请求重放（网络重试） | 返回首次的批次结果，`replayed=true` |
| **并发层** | 数据库唯一约束 + IntegrityError 回滚回查 | 两个线程同时核同一条 | 只有一个 success，另一个 already_processed 或 `409 FAIL_DUPLICATE_OPERATION` |

> **为什么业务层要 UNIQUE(claim_id)**：如果允许同一 claim 有多条核验行，
> 那么"这个学生到底算通过还是退回"就没有唯一答案，看板的"已核验数"也会重复计数。
> 核验是**判定**，不是**日志**——日志可以多条，判定只能一条。
> 若将来要支持"改判"，必须显式设计新版本行 + 生效标记，不能靠多插一行。

---

## 4. 数据模型 `task_review_records`

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | int | PK autoincrement | — |
| `review_id` | str(64) | UNIQUE NOT NULL | 业务主键，`RV-` 前缀 |
| `operation_id` | str(64) | UNIQUE NOT NULL | 请求幂等键 |
| `batch_id` | str(64) | NOT NULL | 同一次批量请求共享；单条操作也生成 |
| `claim_id` | str(64) | **UNIQUE** NOT NULL | 一份提交只有一条判定（业务幂等物理防线） |
| `class_id` | str(64) | NOT NULL | canonical 收敛 |
| `task_version_id` | str(64) | NOT NULL | 任务归属，便于按任务统计 |
| `user_id` | str(64) | NOT NULL | 被核验学生的原始 id（服务端内部用，响应只给 hash） |
| `verdict` | str(32) | NOT NULL | `verified` / `rejected` |
| `comment` | Text | server_default '' | 审核意见，≤500 |
| `reviewer_user_id` | str(64) | NOT NULL | 核验教师原始 id（内部） |
| `reviewer_hash` | str(32) | NOT NULL | 响应里只出现这个 |
| `created_at` | str(32) | NOT NULL | UTC ISO 秒级 |

**索引**：`ix_review_class(class_id)`、`ix_review_task(task_version_id)`、`ix_review_claim(claim_id)`

---

## 5. 审计

| 项 | 规则 |
|---|---|
| 动作名 | `TEACHER_REVIEW_TASK`（冻结字符串） |
| 同事务 | 核验行与审计行必须同一事务提交或回滚 |
| 幂等不重复 | `already_processed` 的那条**不写**审计行（它是重放，不是新动作） |
| 字段 | `record_id=review_id`、`operation_id`、`actor_hash=ctx.user_hash()`、`trace_id=ctx.trace_id` |
| 可对账 | `COUNT(audit_records WHERE action='TEACHER_REVIEW_TASK') == COUNT(task_review_records)` 必须恒成立 |

> 注意：`audit_records.operation_id` **没有** UNIQUE 约束（G13 历史裁决），
> 所以幂等不能依赖审计表，只能依赖 `task_review_records` 的唯一约束。

---

## 6. 接口

### 6.1 批量核验

```http
POST /api/teacher/reviews/batch
X-Session-Token: <teacher token>
Content-Type: application/json

{
  "operation_id": "OP-REV-BATCH-xxx",
  "items": [
    {"claim_id": "CLM-abc", "verdict": "verified", "comment": "轨迹与程序一致"},
    {"claim_id": "CLM-def", "verdict": "rejected", "comment": "缺少第 3 步记录"}
  ]
}
```

响应：

```json
{
  "ok": true,
  "batch_id": "BT-xxx",
  "total": 2,
  "success": 2,
  "already_processed": 0,
  "permission_denied": 0,
  "status_conflict": 0,
  "failed": 0,
  "replayed": false,
  "items": [
    {"claim_id": "CLM-abc", "result": "success", "verdict": "verified",
     "review_id": "RV-xxx", "reviewer_hash": "a1b2c3d4e5f6"}
  ]
}
```

**限制**：单批 `items` 数量 1–100；超过 -> 400 FAIL_SCHEMA（防止一次请求把库拖住）。

### 6.2 核验记录列表

```http
GET /api/teacher/reviews?class_id=C1-SYN&task_id=T-xxx&status=verified&claim_id=CLM-abc
```

### 6.3 单条审核结果（任务详情页"查看审核结果"）

```http
GET /api/teacher/reviews/{claim_id}
```

返回：`claim_id / verdict / comment / reviewer_hash / created_at / task_version_id / batch_id`；
无核验行 -> `404 FAIL_NOT_FOUND`（不是 `verified=false` 的假行）。

---

## 7. 授权边界（绝不因批量而扩大）

1. 批量的**每一条**都要独立做班级归属校验，**不允许**"第一条合法就放行后续"。
2. `ctx.class_scope_ids` 是唯一范围来源；请求体/query 里的 `class_id` 只能**收窄**。
3. 一条跨班 -> 该条 `permission_denied`，其余合法条正常处理（逐项原子）。
4. 全部条目都跨班 -> 仍返回 200 + 逐条 permission_denied（**不是** 403 整批拒绝），
   因为此刻已经进入"逐项处理"语义，整批拒绝会让教师无法判断哪条越权。
   例外：调用者本身不是教师 -> 整批 403。
5. 学生 token 调本接口 -> 403，且**不泄露**任何 claim 是否存在。

---

## 8. 学生原始记录可追溯性

| 纪律 | 说明 |
|---|---|
| 不改写 claim | 核验**绝不** UPDATE `task_claims.status`、`submitted_at` |
| 不改写进度事件 | `training_progress_events` 是 append-only，任何核验动作不得触碰 |
| 可回查 | 学生端可读到教师核验结论（只读回显），但学生自报状态仍是自己的 |
| 可撤销性 | 本版本**不支持**撤销核验；如需改判，必须新版本设计（见 §3 注） |

---

## 9. 批次结果分类（冻结字符串）

| 值 | 含义 | HTTP 层 |
|---|---|---|
| `success` | 本次成功写入 | — |
| `already_processed` | 该 claim 已有核验行 | — |
| `permission_denied` | 跨班 / 无权 | — |
| `status_conflict` | claim 未提交（或状态非法） | — |
| `failed` | 参数错 / 记录不存在 / 其它 | — |

整批 HTTP 状态：只要**进入逐项处理**，一律 `200`；请求本身非法（非教师、body 坏、items 空或超限）-> `400/403`。

---

## 10. 版本

| 版本 | 日期 | 变更 |
|---|---|---|
| v1 | 2026-11-12 | 冻结：逐项原子 + 三层幂等 + 5 类结果 + 3 个接口 |
