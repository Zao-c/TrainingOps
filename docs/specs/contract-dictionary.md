# Phase 01 契约字典 v1.0（唯一权威字段 / 工具接口源）

> 状态：**已冻结（2026-11-08，依据 m00220 连续自主开发授权）**。
> 本文件是 G1–G15 / W1–W4 统一修订后的**单一权威源**：代码、测试、Spec、ADR、测试矩阵一律以本文件为准；若 docs/specs/phase-01-spec.md 或 ADR 候选与本文件冲突，以本文件为准并在后续修订记录中说明。
> 冻结范围：Phase 01 最小 Agent 闭环（P01-C1 → P01-C4）。后续阶段（RAG 多模态、预约审批、资产提取、教案生成、模型训练）的契约另立，不在此处抢先定义。

## 0. 冻结决策对照（G/W 闭合）

| 编号 | 原问题 | 冻结结论 |
| --- | --- | --- |
| G8 | 「3 只读 + 1 写」= 4，#4 提案工具无位置 | **5 工具** = 3 只读 + 1 提案（无正式写） + 1 写 |
| G1 | intent 混入 CONFIRM/MODIFY/CANCEL，resume 语义歧义 | intent 仅 5 值；三态是**输入信号**；resume 由 thread_id + confirm_action 路由 |
| G2/G12/G4 | class_scope 单复数、身份可被入参覆盖 | 统一 `class_scope_ids`（复数列表）；服务端注入，入参携带即 FAIL_SCHEMA + FAIL_AUTHZ（P01-F11） |
| G3/G13 | operation_id 生成方与 UNIQUE 位置三处不一致 | **服务端**在 prepare 阶段生成、与 proposal 1:1；UNIQUE(operation_id) **仅** DifficultyRecord；AuditRecord 以 record_id 关联 |
| G14 | 「五项」vs 6 项真实验收、F06 错映射 S7、trace_id TODO | 6 项真实验收；F06 主用例不含 S7；trace_id 入口生成全链路透传（非 TODO） |
| G10 | 四争议字母与 ADR「选项 B」反转 | 改 P/Q/R/S，裁定 P1 / Q1 / R1 / S1；ADR 文内「选项 B」为历史标签，本文件为权威 |
| G11 | 三份 ADR 错认领 ADR-000x 索引 | 独立候选编号，不占用也不对应 ADR-0001~0008 |
| G12 | ADR-A 实体名 ProgressRecord/教师反馈 与 Spec 不符 | TrainingRun / DifficultyRecord / AuditRecord；教师反馈为后续阶段独立写入路径 |
| G9 | 各工具「数据来源」未显式 | 每工具补「可信数据来源」维度（见 §3） |
| G15 | 节点/工具/用例边界 | verify_citations / compose_answer / compose_result / read_after_write 是**编排节点非工具**；教师查看是 E2E-S6 业务查询故事步；重复提交并入 P01-F04；新增 P01-F11 |
| W1–W4 | 4 类措辞滑移把未执行写成已完成 | 全部改将来式 / 条件式，并注明 Slice 0 实测 HALT-4、docs/PROJECT-SPEC.md 当时不存在 |

## 1. 可信身份（服务端注入，不可覆盖）

```text
TrustedContext(user_id: str, role: Role, tenant_id: str,
               class_scope_ids: List[str], trace_id: str, request_id: str)
```

- 由请求入口（API / 会话中间件）从服务端 session 构造，**不允许**出现在任何工具入参或 LLM 生成参数里。
- 保留字段名集合 `IDENTITY_FIELDS = {user_id, role, tenant_id, class_scope_ids, trace_id, request_id}`；工具入参出现任一保留字段 → `FAIL_SCHEMA`（并在审计中记 `FAIL_AUTHZ` 尝试）。
- `class_scope_ids` 表示「当前身份有权访问的班级 ID 列表」；内部以不可变 tuple 保存，JSON 表现为 list。
- 对外 / Trace 只输出脱敏形式：`user_hash = sha256(user_id)[:12]`、tenant_id、class_scope_ids；**禁止**姓名、学号、明文 user_id、凭据、正文。

## 2. 枚举（冻结，不得增删）

```text
Intent          = ASK_TODAY_TASK | ASK_STEP_KNOWLEDGE | ASK_PROGRESS | REQUEST_DIFFICULTY | UNKNOWN
ConfirmAction   = CONFIRM | MODIFY | CANCEL            （人工确认输入信号，不写进 intent）
FailCode        = FAIL_AUTHZ | FAIL_SCHEMA | FAIL_NOT_FOUND | FAIL_VERSION_CONFLICT
                | FAIL_PERMISSION_EXPIRED | FAIL_BUSINESS_VALIDATION | FAIL_LLM_ROUTE
                | FAIL_TIMEOUT | FAIL_DB | FAIL_DUPLICATE_OPERATION
DifficultyStatus= student_reported | teacher_verified （F09：两条独立写入路径，绝不自动升级）
Role            = student | teacher | admin
ToolName        = get_lesson_task | get_training_progress | search_lesson_materials
                | propose_difficulty_record | save_difficulty_record
READ_ONLY_TOOLS = 前 3 个；唯一写入工具 = save_difficulty_record
```

## 3. 五个工具契约（输入 / 输出 / 身份 / 数据来源 / 权限 / 副作用 / 失败）

所有输入模型使用 Pydantic v2 `ConfigDict(extra="forbid")`；身份字段一律从 `TrustedContext` 注入，不出现在输入。失败统一抛 `ContractError(fail_code, message)`。

### #1 get_lesson_task（只读）
- 输入：`published_task_id: Optional[str] = None`（缺省=当前课次）
- 输出：`task_version_id, goal, steps: List[TaskStep], material_refs: List[str]`
- 数据来源：已发布 PublishedLessonTask / TaskVersion 权威业务表（E2E-S1 种子）；只返回当前版本，不读未授权资料正文。
- 权限：`class_scope_ids` 不含该课次所属班级 → FAIL_AUTHZ。
- 副作用：无写入。失败：FAIL_AUTHZ / FAIL_NOT_FOUND / FAIL_SCHEMA。

### #2 get_training_progress（只读）
- 输入：`training_run_id: str`
- 输出：`self_reported_progress, verified_achievements, unresolved_difficulties: List[DifficultyView]`
- 数据来源：TrainingRun + DifficultyRecord(status=student_reported) + 教师反馈（后续阶段）权威业务表；自报与核验分列，绝不从聊天 / Checkpoint 语义召回拼凑。
- 权限：owner==user_id OR (role=teacher AND class_scope_ids 含该班)；否则 FAIL_AUTHZ。
- 副作用：无写入。失败：FAIL_AUTHZ / FAIL_NOT_FOUND / FAIL_SCHEMA。

### #3 search_lesson_materials（只读）
- 输入：`task_version_id: str, query: str, top_k: int = 3`（1 ≤ top_k ≤ 10）
- 输出：`evidences: List[EvidenceRef]`（evidence_id / file_version / locator / summary 句柄）
- 数据来源：该 task_version 下**已授权**课程资料索引；不返回未授权或错误课次资料；片段正文不进 State。
- 权限：课程资料授权过滤 + class_scope_ids；跨课次命中 → FAIL_AUTHZ（E2E-S3 不得把错误课次资料当依据）。
- 副作用：无写入。失败：FAIL_AUTHZ / FAIL_NOT_FOUND / FAIL_SCHEMA / FAIL_TIMEOUT。

### #4 propose_difficulty_record（提案，**无正式写入**）
- 输入：`training_run_id: str, summary: str (1..500), evidence_refs: List[str] (≤10)`
- 输出：`proposal_id, operation_id, proposal_version: int, normalized_summary, evidence_refs`
- 数据来源：仅当前会话 State 规范化后的 summary 与 evidence_refs 句柄；**不查业务表、不读原始资料正文、不写正式事实**。
- 权限：绑定当前 student，模型不可替他人提案；task_version 未变（变化 → FAIL_VERSION_CONFLICT）。
- 副作用：写 Checkpoint（待确认提案），**不写业务表**；`operation_id` 由服务端在此阶段生成。
- 失败：FAIL_AUTHZ / FAIL_SCHEMA / FAIL_VERSION_CONFLICT / FAIL_NOT_FOUND。

### #5 save_difficulty_record（**唯一写入**）
- 输入：`proposal_id, operation_id, proposal_version: int, confirm_action: ConfirmAction`
- 输出：`record_id, operation_id, status, created: bool`（created=False 表示幂等命中既有结果）
- 数据来源：已确认 proposal（Checkpoint/State）+ DifficultyRecord / AuditRecord 权威业务表。
- 权限：确认者==提案 owner；权限未失效；proposal_version 未变；`confirm_action == CONFIRM`（CANCEL/MODIFY 由 graph 前置路由，传入即 FAIL_BUSINESS_VALIDATION）。
- 副作用：`TrainingService.commit_difficulty` 在**单个数据库事务**内 INSERT DifficultyRecord(status=student_reported) + INSERT AuditRecord；`operation_id` UNIQUE 冲突 → 查询既有结果返回、不重复 INSERT。
- 失败：FAIL_AUTHZ / FAIL_SCHEMA / FAIL_BUSINESS_VALIDATION / FAIL_VERSION_CONFLICT / FAIL_DB / FAIL_DUPLICATE_OPERATION。

## 4. Agent State（7 字段，冻结）

```text
intent, training_run_id, task_version_id, evidence_refs,
pending_proposal, error_code, node_exec_info
```

- 不长期复制整份课程资料与敏感正文；只放句柄。
- `thread_id` 是 Checkpointer 的执行线程 ID，**不是** TrainingRun ID，也不是业务事务 ID。
- Checkpoint 只承载「执行到哪一步 / 待确认提案」，**不是业务事实来源**；正式恢复须按业务表精确读回。

## 5. 业务表（SQLite 为本地替代，PostgreSQL 为目标）

```text
TrainingRun(id, training_run_id UNIQUE, user_id, tenant_id, class_id,
            published_task_id, task_version_id, status)
DifficultyRecord(id, record_id UNIQUE, training_run_id, operation_id UNIQUE,
                 summary, evidence_refs_json, status, proposal_version, created_at)
AuditRecord(id, record_id, operation_id, actor_hash, action, trace_id, created_at)
```

- `status` 默认 `student_reported`；`teacher_verified` **只能**由后续阶段教师独立写入路径产生（F09 硬守卫）。
- 业务写入与审计必须**同一事务**；事务中途异常 → 两者一并回滚（F05）。
- DB 已提交但响应丢失 → 按 operation_id 查既有结果，不再次创建（F06）。

## 6. Trace 白名单（本地 JSONL，脱敏）

```text
trace_id, request_id, user_hash, tenant_id, class_scope_ids,
training_run_id, thread_id, node_name, model_id, prompt_version,
tool_name, validation_result, evidence_ids, response_status,
duration_ms, operation_id, record_id, error_category
```

- 禁止默认记录：完整学生私人对话、密码 / 凭据、原始敏感图片、秘钥、资料正文。
- `trace_id` 于请求入口由服务端生成，随 State→节点→工具→业务服务逐层透传（同一关联 ID）；`request_id` 挂到 trace_id。
- 本地替代：`reports/phase-01/test-evidence/trace.jsonl`，JSONL 结构化日志；不部署外部可观测平台。

## 7. 测试编号映射（冻结）

```text
S1..S7 / S-ALL  = P01-E2E-01 七步 + 全链路（矩阵 §1.1）
P01-F01..F11    = 负向断言（F11=身份不可覆盖；F04 兼重复提交；F06 不含 S7）
T-U1..T-U6      = 契约层单测（本模块）
6 项真实运行验收 = 真实 PG 事务/回滚、真实进程重启恢复、真实 operation_id 幂等、
                  真实跨用户 403、DB 提交后响应丢失读回、真实模型接口 eval 基线
```

> **环境诚实声明**：当前无 PostgreSQL / Docker / psql / 已验证模型接口（Slice 0 实测 HALT-4）。
> 本地以 SQLite + 确定性路由 + Mock 模型接口继续实现与单测，但 SQLite / Mock 结果**一律标注「本地替代」**，
> 不得写成「真实 PostgreSQL / 真实模型 E2E 已通过」。真实环境验收仍列为未闭环阻断项。
