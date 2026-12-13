# D-03 教师看板契约（DASHBOARD CONTRACT）

- 任务：V2-D03-TEACHER-WORKBENCH
- 基线：Git master / HEAD 21c094f（D-02 收口态）
- 状态：**冻结候选 v1**（Agent A 实现、Agent C 独立核对，任一口径变更必须升版本号）
- 生产默认回答模式：`citation_only`（本轮不改）

---

## 0. 一句话

教师工作台的每一个数字都必须能回答六个问题：**分子是什么、分母是什么、状态怎么定义、
怎么算出来的、读的哪张表、被什么权限范围过滤过**。答不出这六问的数字一律不得上页面。

---

## 1. 权限模型（先于一切统计）

| 项 | 规则 |
|---|---|
| 身份来源 | 服务端 `X-Session-Token` -> `DEMO_SESSIONS` -> `TrustedContext`，**绝不**来自请求体/query/header 其它字段 |
| 请求体身份字段 | 出现任何 `IDENTITY_FIELDS` —— **实际集合为 `user_id / role / tenant_id / class_scope_ids / trace_id / request_id`**（见 `src/contracts/identity.py:8`）—— 立即 `400 FAIL_SCHEMA`，且 `detail.also = FAIL_AUTHZ` |
| 注意：`class_id` **不在** IDENTITY_FIELDS | `class_id` 是合法的**收窄参数**（query 里允许传），它的安全性来自"必须 ∈ ctx.class_scope_ids，越界 403"，而不是靠请求体黑名单。若把 `class_id` 加进 IDENTITY_FIELDS，所有带筛选参数的 GET 都会 400，反而破坏功能（D-03-C 独立审查 C-SEC-1 指出）|
| 教师判定 | `ctx.is_teacher()`（role ∈ {teacher, admin}） |
| 班级范围 | **只**来自 `ctx.class_scope_ids`；query 里的 `class_id` 只允许在范围内**收窄**，不允许扩大 |
| 越界语义 | 跨班 -> `403 FAIL_AUTHZ`，**绝不**退化成 `404` 或空列表（空列表会让人误以为"这个班没数据"） |
| 读侧兼容 | 历史班级别名通过 `src/contracts/class_ids.expand()` 展开，写侧一律 `canonical()` 收敛 |
| 脱敏 | 响应体不得出现明文学号；学生标识一律 `sha256(user_id)[:12]`（与 `TrustedContext.user_hash()` 同口径） |

---

## 2. 状态机（统计口径的唯一依据）

```text
            claim()               submit()              review(verified)
  (无记录) ---------> claimed -----------> submitted -----------------> verified
                          |                    |
                          |                    +---- review(rejected) --> rejected
                          |                                              |
                          +----------------------------------------------+
                                    （rejected 后学生可继续补做，
                                      claim.status 不因核验而改写）
```

**关键纪律（继承 F09）**：核验是**独立的教师动作**，它写自己的表，
**绝不改写** `task_claims.status`。因此：

| 概念 | 判据 | 说明 |
|---|---|---|
| 学生自报状态 | `task_claims.status ∈ {claimed, submitted}` | 学生自己的动作结果 |
| 教师核验事实 | `task_review_records` 中是否存在该 claim 的行 | 独立事实，不被自报状态掩盖 |
| 已核验通过 | 存在 `verdict='verified'` 的核验行 | — |

> 为什么不让核验改写 claim.status：一旦改写，"学生什么时候提交的"这个事实就丢了，
> 而"提交时间"是逾期判定和历史追溯的唯一依据。

---

## 3. 指标清单（逐项冻结）

每个指标在 API 响应里都会带一份 `metrics[]` 声明块，字段固定为：
`name / numerator / denominator / rate / status_definition / rule / source_table / scope`。

### M1 授权班级数

| 项 | 值 |
|---|---|
| 分子 | `len(ctx.class_scope_ids)`（去重展开后） |
| 分母 | 无（计数型指标） |
| 状态定义 | 无 |
| 计算规则 | 直接取服务端注入的作用域，**不从数据库猜**、**不从 query 读** |
| 数据来源 | `TrustedContext.class_scope_ids`（会话表） |
| 权限过滤 | 本身即权限边界 |

### M2 班级学生数（应参与人数）

| 项 | 值 |
|---|---|
| 分子 | 无 |
| 分母 | 无 |
| 值 | `COUNT(enrollments WHERE class_id IN expand(class_id) AND role='student')` |
| 状态定义 | 在册学生 = `enrollments.role='student'` |
| 计算规则 | 按人计数，`UNIQUE(user_id, class_id)` 保证不重复 |
| 数据来源 | `enrollments` |
| 权限过滤 | `class_id` 必须在 `ctx.class_scope_ids` 内 |

> **这是所有"率"的分母。** 不能拿"已领取人数"当分母——否则 1 人领 1 人交永远是 100%。

### M3 已领取数

| 项 | 值 |
|---|---|
| 值 | `COUNT(DISTINCT task_claims.claim_id WHERE task_version_id = tv)` |
| 状态定义 | 存在领取行即算已领取 |
| 计算规则 | `UNIQUE(user_id, task_version_id)` 保证一人一任务只有一行 |
| 数据来源 | `task_claims` |
| 权限过滤 | 任务的 `class_id` 必须在作用域内 |

### M4 领取率

| 项 | 值 |
|---|---|
| 分子 | M3 已领取数 |
| 分母 | M2 班级学生数 |
| 计算 | `round(M3 * 100 / M2)`；M2 = 0 -> 0（**不是** 100，不是 NULL） |
| 声明 | 领取率 ≠ 完成率，两者必须分列 |

### M5 进行中数量

| 项 | 值 |
|---|---|
| 值 | `COUNT(task_claims WHERE task_version_id=tv AND status='claimed')` |
| 状态定义 | `claimed` = 已领取未提交 |
| 数据来源 | `task_claims` |

### M6 已提交数 / 提交率

| 项 | 值 |
|---|---|
| 分子 | `COUNT(task_claims WHERE status='submitted')` |
| 分母 | M2 班级学生数 |
| 计算 | `round(已提交 * 100 / M2)`；M2=0 -> 0 |
| 声明 | 提交率 ≠ 完成率（提交不等于核验通过） |

### M7 已核验数 / 核验率

| 项 | 值 |
|---|---|
| 分子 | `COUNT(task_review_records WHERE verdict='verified' AND claim_id ∈ 本任务 claims)` |
| 分母 | M6 已提交数（**不是** M2；核验率回答的是"提交的里面核了多少"） |
| 计算 | `round(已核验 * 100 / 已提交)`；已提交=0 -> 0 |
| 数据来源 | `task_review_records`（Agent B 建设；表不存在时**必须**显式返回 `verified_source="not_available"` 且值为 0，**不得**静默当成 0 而不标注） |

### M8 完成率

| 项 | 值 |
|---|---|
| 分子 | `\|{已提交 claim} ∪ {已核验 claim}\|` —— **并集，不是相加** |
| 分母 | M2 班级学生数 |
| 计算 | `round(完成数 * 100 / M2)`；M2=0 -> 0 |
| 状态定义 | **完成 = 学生已提交**（教师核验是质量环节，不是完成条件） |
| 声明 | 完成率与领取率**分别统计**，禁止用一个数字既当领取率又当完成率 |

> **v1.1 更正（Agent A 在实现中发现，Lead 确认）**：v1 原文写"已提交 + 已核验（互斥计数：一个 claim 只会处于其一）"**自相矛盾**。
> 因为核验**不改写** `task_claims.status`，一条已核验的 claim 其 status 仍是 `submitted`，
> 同时属于两个集合，相加必然**重复计数**（踩反模式 #3）。
> 正确口径是取**并集大小**：`len(submitted_ids | verified_ids)`。业务意图（"交了的 + 核过的"）不变，数学上不重复。

### M9 逾期任务数

| 项 | 值 |
|---|---|
| 值 | `COUNT(published_tasks WHERE status='published' AND deadline <> '' AND deadline < now)` |
| 状态定义 | 逾期 = 有明确 deadline 且已过 |
| 计算规则 | deadline 为空**不算逾期**（未设期限不是逾期） |
| 数据来源 | `published_tasks` |
| 权限过滤 | 班级在作用域内 |

### M10 待核验训练记录

| 项 | 值 |
|---|---|
| 值 | `COUNT(task_claims WHERE status='submitted' AND claim_id NOT IN (SELECT claim_id FROM task_review_records))` |
| 状态定义 | 已提交且**尚无任何核验行** |
| 数据来源 | `task_claims` LEFT JOIN `task_review_records` |

### M11 学生个人进度

| 项 | 值 |
|---|---|
| 计算 | 复用 `src/tasks/progress.compute_progress_summary`（**唯一**进度实现） |
| completed_steps | 该 run 下 `event='step_done'` 的 `DISTINCT step_no` 数量 |
| total_steps | 任务 `steps_json` 的步骤数 |
| percent | `completed * 100 // total`（整数向下取整） |
| 纪律 | 绝不落库百分比；越界 step_no 丢弃（宁少算不多算） |

---

## 4. 接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/teacher/dashboard/classes` | 授权班级列表 + 每班概况 |
| GET | `/api/teacher/dashboard/tasks?class_id=` | 任务列表 + 每任务指标 |
| GET | `/api/teacher/dashboard/tasks/{task_id}` | 单任务明细 |
| GET | `/api/teacher/dashboard/pending?class_id=` | 待核验记录 |
| GET | `/api/teacher/dashboard/students/{user_hash}?class_id=` | 学生进度与历史 |

### 通用筛选参数

| 参数 | 作用 | 越界行为 |
|---|---|---|
| `class_id` | 收窄到单班 | 不在作用域 -> 403 |
| `task_id` | 收窄到单任务 | 不存在 -> 404；跨班 -> 403 |
| `status` | 任务/记录状态过滤 | 非法值 -> 400 FAIL_SCHEMA |
| `date_from` / `date_to` | ISO 日期区间（含端点） | 非法格式 -> 400 |

---

## 5. 反模式清单（Agent C 会逐条攻击）

1. **硬编码数字**：任何 `return {"total": 30}` 之类的常量。
2. **跨班聚合**：`SELECT ... WHERE class_id IN (...)` 里混入了作用域外的班级。
3. **重复计数**：一个学生多条 claim 被算成多个人（必须按 claim 去重 / 按 user 去重分清楚）。
4. **分母漂移**：把"已领取"当"应参与"，把"已提交"当"完成"。
5. **静默 0**：表不存在/查询失败时返回 0 而不标注来源不可用。
6. **越权降级**：跨班返回空列表而不是 403。
7. **明文泄漏**：响应体出现 `U-SYN-A` 之类的明文 user_id。
8. **时间口径**：把本地时区时间当 UTC 比较，导致逾期判定偏移 8 小时。


---

## 7. 率封顶与数据一致性告警（v1.1 新增）

### 7.1 问题

所有率都是 `分子 / 分母`。分子与分母来自**不同的表**，因此存在分子大于分母的可能：

| 场景 | 分子来源 | 分母来源 | 后果 |
|---|---|---|---|
| 历史数据漂移 | task_claims（旧库残留） | enrollments（已清理） | 完成率 >100% |
| 学生退课/转班 | claim 仍在 | enrollment 已删 | 领取率 >100% |
| 插班未注册 | claim 已建 | enrollment 未建 | 完成率 >100% |
| 别名班重复行 | 两种写法各一行 | 契约 M2 按行数计 | 分母虚高（方向相反，率偏低） |

**看板显示 200% 完成率会被教师当场质疑**，而且无法判断是"数据不一致"还是"系统算错"。

### 7.2 规则（冻结）

1. **绝不篡改分子分母**：响应里 `numerator` / `denominator` 必须是计算所用的真实值。
   篡改会掩盖数据不一致，让问题更难定位。
2. **rate 封顶 100**：`rate = min(round(n*100/d), 100)`。
3. **必须同时给出告警标记**：当 `numerator > denominator` 时，
   在 metric 里增加 `over_100: true`，并在 `rule` 末尾追加一句说明
   "分子 N 大于分母 M，可能存在在册人数与领取记录不一致"。
4. **业务方据此排查**：教师看到告警应核对 enrollments / claims 的真实数据，
   而不是相信那个被封顶的 100%。

### 7.3 为什么不是直接报错

率超过 100% 是**数据问题**，不是**请求问题**。用 400/500 报错会让整个看板打不开，
教师失去所有其它正常指标。正确做法是：展示可用数据 + 显著告警 + 保留原始数字。

---

## 8. 版本与变更


| 版本 | 日期 | 变更 |
|---|---|---|
| v1 | 2026-11-12 | 初版冻结：11 项指标 + 5 个接口 + 8 条反模式 |
| v1.1 | 2026-11-12 | 三处更正：① M8 完成数由"相加"改为**并集**（v1 自相矛盾，会重复计数，Agent A 发现）；② §1 澄明 `IDENTITY_FIELDS` 实际集合不含 `class_id`，`class_id` 是合法收窄参数（D-03-C 审查 C-SEC-1）；③ 新增 §7 率封顶与数据一致告警（分子>分母时 rate 封顶 100 并标记 `over_100`，不篡改原始分子分母） |
