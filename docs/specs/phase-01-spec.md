# Phase 01 阶段 Spec（草案·未批准）

> **状态**：**契约已冻结 v1.0（2026-11-08，依据 m00220 连续自主开发授权）**；原「讨论草案 / 未批准 / 未授权编码」状态已被 m00220 取代。本文件现为 Phase 01 实现依据；G1–G15 / W1–W4 已统一修订，权威字段与工具接口以 docs/specs/contract-dictionary.md 为准。
> **授权边界**：依据 m00220「V2 开发工作模式调整：授权连续自主开发」，主代理获准在独立 V2 工作区内连续开发（代码/测试/配置/本地 Git Commit/依赖安装），无需逐切片等待批准；安全边界不变（不动原始五个一级目录与 V1 仓库、不上传真实教学资料/学生信息/凭据、不公开推送、不付费、不未授权外部部署、不把 Mock 冒充真实验收、不跳过失败测试）。
> **依据**：training-ai-platform-v2/V2 总体方案 V1.0.md（正文标题「总体方案 V1.1：针对 V1.0 的定向修订评审稿」，259 行）§1/§2/§3/§4/§6/§9；由只读子代理 B（依赖图+最小契约）、C（测试矩阵）产出，主代理整合复核。
> **权威边界**：docs/02-domain-model.md 与 docs/03-system-architecture.md 自述「Phase 00 讨论稿，未批准；字段/主键/约束/基数/生命周期尚未确定」，**不可当作字段名、关系或技术栈权威**；命名一律以 V1.1 §1 已确认主链为准。V1.1 引用的独立「V1.0 全文基线」无磁盘文件，本 Spec 不杜撰其内容。
> **证据口径**：文中「拟定命令」「计划测试」均标注「拟定、尚未创建或执行、不得写成已通过」；（原稿 2026-11-08 早前状态：本阶段**无任何真实测试证据**，V1.1 §4.3、§5 状态声明、§9）。
> **第四轮补记（2026-11-08 08:00，m01154「真实 Agent 集成升级」）**：本 §0–§11 是契约冻结时的规划基线文本，
> 其中「无任何真实测试证据 / 异常报告属 Phase 02 / 真实模型 eval 拟定 / 120 passed」等均为**历史快照**，
> 不代表当前实现状态。当前实现、测试、评测与 HALT-4 收窄后的诚实清单一律以 `docs/HANDOFF.md` §9.8 与
> `reports/phase-01/test-evidence/EVIDENCE-MANIFEST.md` 为准；本文件末尾 §12 追加第四轮变更摘要。

---

## 0. 本阶段目标与边界（一个最小 Agent 闭环）

**唯一目标（V1.1 R-01 / §3 Phase 01 行）**：形成一条可独立验收的 `查询 → 路由 → 工具 → 确认 → 写入 → Trace → 恢复` 闭环，产品主线仍是 `CourseProject → Lesson → PublishedLessonTask → TrainingRun`，不是预约 CRUD、不是通用聊天机器人（§1 保持不变）。

**最小正向故事（P01-E2E-01，§4.1）**：学生以所属班级身份进入已发布课次 → 问「今天要做什么」→ 问某步骤如何理解 → 说「第二步还不会，帮我记录」→ Agent 呈现明确提案并 **中断等待确认（此时业务库记录数不变）** → 学生确认后业务服务以 **事务/幂等** 写入一条 `student_reported` 困难记录 → 负责教师在其权限范围内可见（状态**不是** `teacher_verified`）→ 进程重启/新会话后按 TrainingRun 精确恢复训练事实。

**Phase 01 范围（§3 Phase 01 行）**：轻量课次/TrainingRun、LangGraph 状态与路由、`3 个只读工具 + 1 个提案工具（无正式写入） + 1 个困难记录写工具` = 5 工具、人工确认、持久化 Checkpoint、结构化 Trace、最小教师查看界面或 API、教师可见记录。

---

## 1. 依据与追溯

| 契约点 | V1.1 锚点 | 本 Spec 章节 |
| --- | --- | --- |
| 节点图 / 写入确定性 | §2.1（43-56 行） | §2 |
| 五工具 / Pydantic / 可信身份 | §2.2（60-68 行） | §3 |
| 四类状态权威来源 | §2.3（70-75 行） | §5 |
| 人工确认 / operation_id / 失败恢复 | §2.4（77-84 行） | §4、§5 |
| 阶段范围 / 退出证据 | §3（88-99 行） | §0、§7 |
| E2E 七步 / F01—F10 | §4.1、§4.2 | §6 |
| 测试/评测/证据 | §4.3、§4.4、§6.1、§6.2 | §7、docs/specs/phase-01-test-matrix.md |
| 不做清单 / 启动门槛 | §6.3、§9 | §8、§9 |

---

## 2. 最小 Agent 闭环：State、节点与条件边（整合子代理 B，§2.1/§2.3）

### 2.1 节点图（确定性写入，模型只在只读白名单内选工具）

```text
入口 / 权限上下文(服务端, 注入 user_id·role·tenant_id·class_scope_ids)
   → load_training_context(确定性, 只读)
   → route_intent(LLM 或确定性混合分类; 唯一允许模型参与「选工具」的节点)
        ├─ ASK_TODAY_TASK      → get_lesson_task          → compose_answer
        ├─ ASK_STEP_KNOWLEDGE  → search_lesson_materials  → verify_citations → compose_answer
        ├─ ASK_PROGRESS        → get_training_progress    → compose_answer
        ├─ REQUEST_DIFFICULTY  → prepare_difficulty_proposal → human_confirm(interrupt)
        │                          ├─ CANCEL → end_without_write        (无写入、无成功审计)
        │                          ├─ MODIFY → 回 prepare(proposal_version+1)
        │                          └─ CONFIRM → validate_and_commit → save_difficulty_record
        │                                          → read_after_write → compose_result
        └─ UNKNOWN             → 降级/拒答(不硬猜工具、不虚构来源)
```

**硬约束（§2.1 约束行 56）**：不是让模型自由决定写入 SQL；模型可选取**已授权只读工具**；写入由**确定性路由 + 业务服务**完成；节点须可单测。模型不得指定 save_difficulty_record、不得绕过 human_confirm。

**图/工具/用例边界（契约冻结裁定）**：`verify_citations` / `compose_answer` / `compose_result` / `read_after_write` 是**编排节点**，不是 5 工具契约中的工具，不另建 Schema；「教师查看」是 E2E-S6 的**业务查询故事步**（由 §3 #2 get_training_progress 或最小教师查询 API 承载），不新增图节点；「重复点击/重复提交」并入 `P01-F04`，不另设独立用例 ID；新增 `P01-F11` 承载「可信身份不可被入参覆盖」的专门断言（对应 G4）。

### 2.2 Agent State 字段（§2.3，均不含敏感正文）

| 字段 | 类型/枚举 | 来源 | 约束 |
| --- | --- | --- | --- |
| `intent` | ASK_TODAY_TASK / ASK_STEP_KNOWLEDGE / ASK_PROGRESS / REQUEST_DIFFICULTY / UNKNOWN | route_intent | 白名单；UNKNOWN→降级。CONFIRM/MODIFY/CANCEL 是人工确认三态**输入信号**，不写入 intent；resume 由服务端按 thread_id + confirm_action 路由 |
| `training_run_id` | UUID | 可信上下文 + load_training_context 服务端绑定 | 须属已授权班级；与 thread_id 语义隔离，不可互当外键 |
| `task_version_id` | 已发布版本 ID/哈希 | get_lesson_task / load_training_context | 必须 current published；版本变化使 pending_proposal 失效(§2.4) |
| `evidence_refs` | list[EvidenceRef{evidence_id,file_version,locator,summary}] | search→verify_citations | 仅句柄+摘要，禁存整份资料/原文；须核验通过才可入 compose |
| `pending_proposal` | Proposal 或 null | prepare_difficulty_proposal | 中断前不写业务库；重启由 Checkpoint 恢复 |
| `error_code` | 共享失败分类枚举 或 null | 节点/服务 | 失败不得置成功；供降级与 Trace |
| `node_exec_info` | {current_node,visited_nodes,route_decision,retry_count,model_id,prompt_version} | 图执行 | 供断点恢复；不含正文 |

**禁止放入 State（§2.3 + §6.1 + F02）**：整份课程资料/片段正文、学生私人对话全文、原始敏感图片/二进制、密码/秘钥/token、跨学生记录正文、PII 明文。

### 2.3 可信身份来源（全工具统一，§2.2）

`user_id / role∈{student,teacher} / tenant_id / class_scope_ids` 由**服务端已鉴权 session** 经 load_training_context 注入 State；**不接受模型或用户入参携带/覆盖**；入参一律经 Pydantic 类型/枚举/长度/跨字段校验 + 业务层按字段值校验。任何入参企图设置身份字段 → FAIL_SCHEMA + FAIL_AUTHZ。

### 2.4 共享失败分类枚举（§2.4「分类明确」/F08；失败不得称已保存）

FAIL_AUTHZ(403 越权) / FAIL_SCHEMA(缺参·非法ID·超长) / FAIL_NOT_FOUND / FAIL_VERSION_CONFLICT(任务版本变化) / FAIL_PERMISSION_EXPIRED / FAIL_BUSINESS_VALIDATION / FAIL_LLM_ROUTE(错路由) / FAIL_TIMEOUT(工具/网络超时) / FAIL_DB(事务异常) / FAIL_DUPLICATE_OPERATION(operation_id 重放→转幂等返回，非错误)。

---

## 3. 五个工具契约（§2.2）—— 逐工具列「可信身份来源 / 权限 / 副作用」

> 统一：身份字段不出现在输入；Pydantic 校验 + 业务校验；只读工具天然幂等；所有工具挂 trace_id 串联（§6.1）。每个工具已补「可信数据来源」维度（G9 闭合）；工具计数口径统一为 3 只读 + 1 提案 + 1 写 = 5（G8 闭合）。

### #1 get_lesson_task（只读）
- **输入**：published_task_id（可选，缺省=当前课次）；training_run_id/class_scope_ids 由服务端上下文注入。
- **输出**：task_version_id, lesson_id, published_task_id, objectives, steps[], material_refs[](evidence_id,file_version,locator), published_at。
- **可信身份来源**：可信上下文 user_id，须属该班级（§2.2 服务端验证所属班级）。
- **可信数据来源**：已发布 PublishedLessonTask / task_version_id 的权威业务表（教师发布或预置，E2E-S1 种子）；只返回当前版本、不读未授权资料正文、不取旧版或别班版本。
- **权限校验**：class_scope_ids 不含该班 → FAIL_AUTHZ。
- **副作用**：**只读**；幂等键：无；trace_id 关联。
- **失败**：FAIL_AUTHZ / FAIL_NOT_FOUND / FAIL_SCHEMA / FAIL_VERSION_CONFLICT。命中 E2E-S1,S2；F02,F03。

### #2 get_training_progress（只读）
- **输入**：training_run_id（必填，须与身份绑定一致）。
- **输出**：self_reported_progress, verified_outcomes, unresolved_difficulties[](record_id,status,summary), task_version_id。
- **可信身份来源**：本人 或 有权教师（§2.2）。
- **可信数据来源**：TrainingRun + DifficultyRecord（status 仅 student_reported）+ 教师反馈（若存在）的权威业务表；自报与核验分列，绝不从聊天/Checkpoint 语义召回拼凑。
- **权限校验**：owner==user_id OR (role=teacher AND class_scope_ids 含该班)；否则 FAIL_AUTHZ。
- **副作用**：**只读**；幂等键：无。
- **失败**：FAIL_AUTHZ / FAIL_SCHEMA / FAIL_NOT_FOUND / FAIL_TIMEOUT。命中 E2E-S6,S7；F02,F10。

### #3 search_lesson_materials（只读）
- **输入**：task_version_id（**强制来自上下文，模型不可改**）, query(str≤N), top_k(int 1..K)。
- **输出**：evidence_refs[](evidence_id,file_version,locator,summary,score)。
- **可信身份来源**：课程资料授权过滤 + class_scope_ids（§2.2）。
- **可信数据来源**：该 task_version_id 下已授权的课程资料索引（evidence_id/file_version/locator/summary 句柄）；不返回未授权或错误课次资料，不把片段正文塞进 State。
- **权限校验**：仅返回该 task_version 授权资料；跨课次/未授权资料不得命中（E2E-S3 不得把错误课次资料当依据）。
- **副作用**：**只读**；幂等键：无（可按 query+version 缓存）。
- **失败**：FAIL_AUTHZ / FAIL_SCHEMA / FAIL_NOT_FOUND / FAIL_TIMEOUT。命中 E2E-S3；F02,F03,F08。

### #4 propose_difficulty_record（不写正式训练事实）
- **输入**：training_run_id, summary（规范化≤N）, evidence_refs[]。
- **输出**：proposal_id, proposal_version, normalized_summary, operation_id（预备）, shown_text_elements。
- **可信身份来源**：绑定当前 student；模型不可替他人提案。
- **可信数据来源**：仅来自当前会话 State 的规范化 summary 与 evidence_refs 句柄；**不查业务表、不读取原始资料正文、不写正式事实**；operation_id 由服务端生成。
- **权限校验**：owner 校验；task_version 未变（§2.4 原任务版本变化→提案失效）。
- **副作用**：**无正式写入**——提案仅存 State/Checkpoint，不 INSERT 业务表（E2E-S4 库记录数不变）。
- **幂等键**：proposal_id；operation_id 此阶段仅预备、不触发写。
- **失败**：FAIL_SCHEMA / FAIL_AUTHZ / FAIL_VERSION_CONFLICT / FAIL_BUSINESS_VALIDATION。命中 E2E-S4；F01,F03。

### #5 save_difficulty_record（唯一写入工具）
- **输入**：confirmed_proposal{proposal_id,proposal_version,operation_id}, expected_task_version_id, confirm_token（来自真实三态确认，非模型）。
- **输出**：record_id, operation_id, final_status=**student_reported**, audit_id, committed_at。
- **可信身份来源**：服务端身份 + 明确确认；模型/用户不可覆盖 user_id/role/class。
- **可信数据来源**：已确认的 proposal（来自 Checkpoint/State）+ 权威业务表 DifficultyRecord / AuditRecord；写入前按 operation_id 查既有结果，命中即幂等返回、不重复 INSERT。
- **权限校验**：确认者==提案 owner；权限未失效；proposal_version 未变；operation_id 未曾用（§2.4）。
- **副作用**：**写入**——TrainingService 单本地事务：INSERT DifficultyRecord(status=student_reported) + INSERT AuditRecord，一并提交（§2.3/F05）。
- **幂等键**：operation_id + DB UNIQUE(operation_id)；同 operation_id 重放→返回既有 record_id/结果，不新增（F04）。
- **失败**：FAIL_AUTHZ / FAIL_SCHEMA / FAIL_PERMISSION_EXPIRED / FAIL_VERSION_CONFLICT / FAIL_DUPLICATE_OPERATION(→幂等返回) / FAIL_DB(事务回滚) / FAIL_TIMEOUT(按 operation_id 查询，不盲写)。命中 E2E-S5；F04,F05,F06,F09。

---

## 4. 人工确认提案与三态（§2.4，命中 E2E-S4 / F01,F03；F07 属 §5.2/§6.2 重启恢复）

展示给学生的内容：training_run_id 短标识、规范化困难摘要、可选证据条数+定位、提案版本、明确状态说明「将记为【学生自报，待教师核验】」、预计写入对象（一条困难记录+审计）、确认/修改/取消三个可点选动作。**禁止**出现「教师已核验 / 已掌握 / 已保存成功」字样（F09）。

- `proposal_id`(UUID)、`proposal_version`(int，MODIFY 时 +1)、`training_run_id`、`summary`(≤N，不放原始对话全文)、`evidence_refs`(仅句柄)、`operation_id`(一次业务变更唯一标识，与提案 1:1，重试依据 F04/F06)。
- **三态为真实学生输入，非模型代选**：CONFIRM→validate_and_commit；MODIFY→回 prepare(proposal_version+1)；CANCEL→end_without_write（不写库、无成功审计）。
- **产品体验约束（§9(5)）**：普通提问不强制创建新任务、不重复确认、不额外打卡；正式写操作须有清晰一次确认，且有**不依赖 AI 的快捷入口**。

---

## 5. 业务数据 / Checkpoint / Trace 契约（§2.3、§2.4、§6.1）

### 5.1 业务数据（正式事实唯一权威，整合子代理 B）
- `TrainingRun`：training_run_id(PK), course_project_id, lesson_id, published_task_id, current_task_version_id, student_user_id, class_scope_id, status, created_at；来源=教师发布/预置(E2E-S1)；禁存敏感正文。
- `DifficultyRecord`：record_id(PK), training_run_id(FK), operation_id(UNIQUE), summary, evidence_refs(jsonb 仅ID), status enum{student_reported, teacher_verified}, created_at, committed_at。status **只能**由 save_difficulty_record 以 `student_reported` 落地；`teacher_verified` 仅教师核验动作（不在 Phase 01 Agent 写路径内）；模型宣称「学生已掌握」不得产生（F09）；禁止 student_reported→teacher_verified 由模型/写工具跃迁。
- `AuditRecord`：audit_id(PK), operation_id(与业务配对唯一), training_run_id, actor_user_id(脱敏/服务身份), action=CREATE_DIFFICULTY, before/after_status, result, trace_id, committed_at；与 DifficultyRecord **同一本地事务**（§2.3）；CANCEL/拒绝→无成功审计(F01)；DB 异常→业务+审计均回滚(F05)。
- `operation_id 唯一约束`：DB UNIQUE(operation_id) **仅落在 DifficultyRecord**（单一权威表）；AuditRecord 通过 record_id 外键关联、不另设 UNIQUE。operation_id 由**服务端**在 prepare_difficulty_proposal 阶段生成、与 proposal 1:1 绑定，写入时随提案携带、客户端不可覆盖；是 F04/F06 硬保证，不能只靠应用层去重；UNIQUE 冲突→查询既有结果返回。
- `thread_id 与 TrainingRun 语义隔离`：thread_id 是 LangGraph 可恢复执行线程标识，**不是** TrainingRun ID、不是业务事务 ID（§2.3）。正式未解决困难按 training_run_id 精确读回（E2E-S7）；恢复中断工作流才用 thread_id + 持久 Checkpoint；禁止把 thread_id 当业务外键或做语义召回。

### 5.2 Checkpoint（§2.3、§2.4）
- thread_id：稳定、与 TrainingRun 正交；服务端首次入图生成并绑定(user_id, training_run_id, trace_id)，模型不可改。
- **持久 Checkpointer**（PostgresSaver 类）；内存 Checkpointer 不满足 F07。
- interrupt 恢复：human_confirm 调 interrupt() 持久化 pending_proposal + node_exec_info；重启后用原 thread_id resume，三态输入作为 resume command 传入。
- 避免不可逆副作用（6 条）：①写前置 operation_id UNIQUE；②写节点前 Checkpoint 先落 operation_id 状态；③resume 先按 operation_id 查是否已完成，已存在则跳过写入直接 read_after_write→compose_result；④中断前所有节点禁止任何业务 INSERT；⑤审计与业务同事务、失败回滚；⑥响应丢失按 operation_id 查询不盲写。

### 5.3 Trace 最小结构（§6.1）
字段白名单：trace_id(全链路) / request_id / 脱敏身份(user_id 哈希+tenant_id+class_scope_ids，不含姓名学号明文) / training_run_id / thread_id / node_name / model_id+prompt_version / tool_name / validation_result(pass|fail+code，不记原始参数值) / evidence_ids[](不记片段正文) / response_status / duration_ms / operation_id / record_id / error_category。Agent 与业务服务用同一 trace_id 串联（§2.4）。
**禁止默认记录**：完整学生私人对话、密码/秘钥/token、原始敏感图片/二进制、课程资料整段正文、跨用户记录内容、PII 明文。可先本地结构化 JSONL，评估后再选 OpenTelemetry/LangSmith；不要求首阶段部署外部可观测平台。

---

## 6. 正反路径（§4.1 / §4.2，摘要；详细矩阵见 docs/specs/phase-01-test-matrix.md）

### 6.1 正向 P01-E2E-01 七步
`S1` 教师发布/预置 1 个已授权 PublishedLessonTask（四级链完整、服务端绑定班级）→ `S2` 学生问「今天要做什么」，Trace 证调用 get_lesson_task 返回当前正确 task_version_id（不返旧/别班）→ `S3` 问步骤理解，Trace 显示 search_lesson_materials 返回确切证据引用，不把错误课次资料当依据 → `S4`「帮我记录」生成结构化 proposal 并 interrupt 等待确认，**业务库记录数不变** → `S5` 确认后创建恰好 1 条 student_reported 困难记录 + 同事务审计，返回同一 operation_id 结果 → `S6` 负责教师可见，状态恒 student_reported、非 teacher_verified → `S7` 结束线程/重启/新会话，按 TrainingRun 精确读回未解决困难，中断工作流用持久 Checkpoint + 原 thread_id 恢复。

### 6.2 负向/故障 P01-F01—F10（逐条硬断言）
`F01` 拒绝保存→不新增记录、无成功审计；`F02` 跨学生/跨班级→服务端 403、Trace 不泄露正文；`F03` 参数缺失/非法ID/超长→Schema 或业务层拒绝、不写入；`F04` 同一 operation_id 重试/重复点击→最多一条、重试返回一致结果；`F05` 写入事务中途异常→业务+审计均回滚、不报成功；`F06` DB 已提交响应丢失→按 operation_id 查既有结果、不再次创建；`F07` 确认前进程重启→持久 Checkpoint + 稳定 thread_id 恢复待确认提案；`F08` LLM 错路由或工具超时→分类错误有 Trace、可理解降级、不虚构来源；`F09` 模型宣称「学生已掌握」→不得产生教师核验状态；`F10` 教师查看非管辖班级→不能读私人训练记录。

---

## 7. 确切通过条件（§4.3、§4.4、§6.2；不得伪造指标）

> 「Phase 01 通过」**当且仅当**以下全部成立；任一不满足即不得宣布通过。

1. **P01-E2E-01 的 7 步与全部已承诺的 P01-F01—F11 均有真实执行证据且通过**（§4.3 原句）；证据含原始 stdout/stderr、退出码、Git Commit、Python/依赖版本、配置与模型标识、数据库种子/数据集版本、实际命令、测试数量与失败原因、Trace/结果文件路径、最终解释（§6.2/§4.4）。
2. **六项真实运行验收不可由 Mock 替代**（与 docs/specs/phase-01-test-matrix.md §2(B) 一致）：真实 PostgreSQL 事务与回滚、真实进程重启后 Checkpoint 恢复、真实 operation_id 幂等、真实跨用户/跨班 403、DB 已提交而响应丢失后按 operation_id 读回、真实模型接口 eval 基线。**仅 Mock 通过 ≠ 阶段验收通过**（§4.3、§2.4；§5.3 类比）。
3. **阻断缺陷（任一出现即停）**：跨用户泄露 / 越权写入 / 重复业务写入 / 伪造教师核验(student_reported 被写成 teacher_verified) / 取消仍写入 / 回滚不完整 / Checkpoint 无法重启恢复 / Trace 含敏感正文 / 响应丢失后盲目再写 / 虚构来源·把失败称已保存 / 真实执行证据缺失 / 把拟定命令或指标写成已通过 / 数据合规违规。完整 B01—B13 见 docs/specs/phase-01-test-matrix.md §6。
4. 教师可见困难记录状态恒为 `student_reported`，全库不得出现由模型产生的 `teacher_verified`（§4.1 步骤 5—6；F09）。
5. **模型工具选择准确率先记录基线，再依实际样本制定阈值；不得写「已达 95%」或任何未实测指标**（§4.3 原句）。
6. §9 待批准事项（授权样本/环境/契约映射再次授权/Phase 00 骨架与 Manifest 独立核验）未闭环前，不得宣布阶段验收通过、不得进行仓库写入与编码。

> （原稿状态，历史快照）所有 `python -m pytest -q tests/...` 命令均曾为**拟定、尚未创建或执行、不得写成已通过**（§4.3）。
> **第四轮补记**：`tests/unit/` 已真实建立并复跑，`.venv/Scripts/python.exe -m pytest tests/ -q -o addopts=""` →
> **133 passed, 1 warning, EXIT=0**（含 13 个真实模型 stub 单测）；真实 DeepSeek flash 模型 40 样本 eval 已真实执行
> （准确率 1.0 / 0 mismatch / 负例安全率 1.0，仅记录基线、无 95% 声称）。但 §7 的「六项真实运行验收不可由 Mock 替代」
> 中**真实 PostgreSQL 事务与回滚、真实进程重启后 Checkpoint 恢复**仍未闭环；**仅 Mock 通过 ≠ 阶段验收通过**护栏不变。

---

## 8. 明确不在本阶段做的功能（§3 Phase 01 行 + §9 + §1 + §2.3 + §6.1 + §6.3）

- 产品：不做预约 CRUD 系统 / 通用聊天机器人；不偏离 CourseProject→Lesson→PublishedLessonTask→TrainingRun 主线（§1）。
- 不实现完整图片资产库、复杂前端、高级检索；完整移动端体验后移；最小教师查看界面或 API 才在 Phase 01 出现（§3）。
- 完整图片资产库/图片语义索引/PPT 教学 Skill 后移 Phase 04；多模态异常/真实报警图片后移 Phase 02；不批量吞入未知授权文件（§3、R-04/R-05）。
- 写入领域：Phase 01 只用「训练困难记录」一个写工具；异常报告/故障报告（第二写入领域）属 Phase 02；预约/审批/设备限制/工单属 Phase 03（R-03）。
- 状态：Phase 01 落地 status 恒 `student_reported`；不做 teacher_verified 自动跃迁；长期记忆不作 Phase 01 完成前提；不做语义召回恢复（§2.3、F09）。
- 技术研究：不启动 SFT/DPO/llama.cpp/AutoDream/复杂 RAG 重排/向量检索/图像向量/MCP（§6.3 启动门槛未满足）；不预设 Qwen3-VL 可在当前机器运行（§9(2)）。
- 架构：不做通用审批引擎、分布式微服务、通用 LMS/自动排课；模块化单体优先、业务服务与 Agent 分离仍是候选（docs/03 未批准）。
- 可观测：首阶段不部署外部可观测平台；不默认记录完整对话/密码/原始敏感图片/秘钥（§6.1）。
- 流程：普通提问不强制创建新任务/重复确认/额外打卡；正式写操作须有清晰一次确认且不依赖 AI 的快捷入口（§9(5)）。
- 工程纪律：未获再次明确授权前不写仓库、不编码；不复制 V1/PartResolver/第三方代码·数据·结果；不把拟定 pytest 命令写成「已通过」；不将提出指标写成已达。

---

## 9. 前置授权闸门（§9 五项，未批准不得编码）

1. 确认 Phase 01 真实授权课次样本/资料范围/角色/测试账号（**仅个人开发授权数据或明确合规合成数据**）。
2. 选择并验证可运行的本地/受授权模型接口与 PostgreSQL/Checkpoint 环境。
3. 把 P01/P02 契约映射到 docs/PROJECT-SPEC.md 与阶段 Spec，并经**用户再次明确授权**后才写入仓库及编码。
4. 本地核验 Phase 00 骨架与 Manifest（旧报告不等于本稿独立复验）。
5. 保持产品体验约束（§9(5)）。

> 子代理 B 提出的 4 个 HALT 停机条件：HALT-1 授权闸门 / HALT-2 阻断缺陷 / HALT-3 写路径结构闸门(operation_id UNIQUE 未落地·Checkpointer 非持久·业务与审计不同事务) / HALT-4 环境闸门。详见 docs/phase-01-implementation-breakdown.md。

---

## 10. 待用户/ChatGPT 决策的争议项（指向 ADR 候选，非正式 ADR）

| # | 争议 | 候选选项 | 主代理倾向（待拍板） | ADR 候选文件 |
| --- | --- | --- | --- | --- |
| P | State vs DB vs Checkpoint 权威边界 | P1 严格分层(DB 唯一事实来源) / P2 Checkpoint 作事实缓存 | **P1**（§2.3 要求精确读回、避免双写漂移与敏感正文入 Checkpoint） | docs/adr/candidate-adr-state-db-checkpoint.md（文内候选倾向=选项 B） |
| Q | 写决策机制（模型 vs 确定性服务） | Q1 提案→interrupt→确定性业务服务事务写入+operation_id 幂等 / Q2 模型直接决定写入 / Q3 仅前端防重复 | **Q1**（满足 F01/F04/F05/F06/F09）；operation_id 生成时机已由 §5.1 冻结为服务端 prepare 阶段，不再作为争议项 | docs/adr/candidate-adr-confirmation-idempotency.md（文内候选倾向=选项 B） |
| R | 日志/Trace 隐私边界 | R1 本地 JSONL + 字段白名单+脱敏 / R2 首阶段即接外部可观测平台 | **R1**（§6.1 明文、F02 不泄露正文、§9(1) 合规未定） | docs/adr/candidate-adr-trace-privacy.md（文内候选倾向=选项 B） |
| S | route_intent 是否允许 LLM 选工具 | S1 白名单内 LLM 选只读工具 / S2 全确定性关键词路由 | **S1**（§2.1 混合分类；写入链仍确定性） | 见本 Spec §2.1；未单独建 ADR |

> 三份 ADR 均标注「候选技术取舍 / 未批准 / 非正式 ADR」，未占用 docs/adr/README.md 的 ADR-0001~0008 正式索引。

---

## 11. 配套文档

- Phase 00 收口对照表：docs/phase-00-closeout-checklist.md
- 实施任务拆解（交付③）：docs/phase-01-implementation-breakdown.md
- 测试矩阵 / 拟定命令 / 数据需求 / 学习模板 / 阻断清单（子代理 C 成果）：docs/specs/phase-01-test-matrix.md
- ADR 候选 A/B/C：docs/adr/candidate-adr-*.md
- 主人指南：learning/phase-00/owner-guide.md
- 交接：docs/HANDOFF.md

**声明**：本 §0–§11 为契约冻结时的只读整合规划草案（历史基线）；原稿当时未创建任何业务代码、未执行任何测试或命令、
未声称任何验收已通过。第四轮（m01154）已真实落码与测试，当前状态见 `docs/HANDOFF.md` §9.8；原稿「未编码/未测试/无证据」
表述一律按历史快照理解，不得据此否认已落盘的真实代码与真实命令输出，也不得据此宣布 Phase 01 真实验收通过。

---

## 12. 第四轮补记：真实 Agent 集成升级（2026-11-08 08:00，m01154）

> 本节为**实现后补记**，只记录相对 §0–§11 契约冻结基线的真实增量；不回改历史规划文本，
> 不把新增能力写成「已通过 Phase 01 真实验收」。与 `docs/HANDOFF.md` §9.8 互为索引。

### 12.1 授权与范围

- 用户 m01154「V2 下一阶段：真实 Agent 集成升级」+ 标题明确授权「平台测试 可以使用我在本地留的
  api key的deepseek flash」；要求区分 DSH 开发模型（HY4）与平台运行时模型（DeepSeek flash）；
  先用合成数据验证真实模型工具调用；不擅自购买服务、不读取/泄露凭据、不上传真实学生数据。
- 本轮允许主代理用子代理并行开发/测试/审查、正常技术问题自行解决；保留学习文档随真实代码更新；
  不用大批新规划文档代替实施；完成后统一交接。

### 12.2 相对契约基线的真实增量（不改冻结枚举与工具数）

| # | 基线（§0–§11） | 第四轮真实增量 | 证据 |
| --- | --- | --- | --- |
| 1 | 路由=确定性 `DeterministicRouter`（LOCAL SUBSTITUTE） | 新增 `src/agent/model_router.py::RealModelRouter`，真实 deepseek-flash 经 `chat/completions` function calling 输出 5 个 Intent 之一；`tool_choice="auto"`（实测 `required` 被 HTTP 400 拒）、`max_tokens=600`、空/空白本地短路 UNKNOWN、异常降级 UNKNOWN 不抛；**默认仍确定性路由**，注入可选 | `scripts/probe_real_model.py` / `tests/unit/test_real_model_integration.py`（13 stub 单测） |
| 2 | `verify_citations` 编排节点只核验业务库 EV-SYN-* 句柄 | 增可选 `rag_service`：注入时走 `CourseRAGService.search(CH-SYN-*)` + 第二次 `verify_citations(ids)` 独立回查，仅 `resolved` 且 `all_resolved` 才作答；None 时 EV-SYN-* 原路径逐字保留 | `src/agent/nodes.py` / `scripts/_probe_integration.py` |
| 3 | 写入领域仅「训练困难记录」；异常报告属 Phase 02 | 新增 `src/agent/anomaly_nodes.py`，`build_graph(write_kind="anomaly")` 把异常报告写入**接进主 Agent 图**（复用 REQUEST_DIFFICULTY 意图、**不新增 Intent 枚举值**、同一 `interrupt()`/CONFIRM 人工确认闸门、单事务、operation_id 幂等、取消不写、读回命中）。**注意：这是对 §8「异常报告属 Phase 02」的实现性扩展，不改变正式 Phase 02 范围裁定** | `src/agent/anomaly_nodes.py` / `integration-probe-result.json` |
| 4 | 真实模型接口 eval 基线「拟定」 | `scripts/eval_real_model.py` 真实跑 40 样本全合成 golden set：准确率 1.0 / 0 mismatch / 负例安全率 1.0；确定性历史基线 0.9333 / 6 mismatch 保留作对照、不改写 | `intent-eval-real-model-summary.json` / `intent-eval-real-model-detail.jsonl` |
| 5 | 「无任何真实测试证据 / 120 passed」 | 全套 `pytest tests/ -q -o addopts=""` → **133 passed, 1 warning, EXIT=0**；真实模型演示 4 回合（含两进程 Checkpoint 恢复 + 注入负例） | `pytest-full-133.stdout.txt` / `real-model-demo-result.json` |

### 12.3 HALT-4 收窄（相对 §9「环境闸门」）

- ✅ 已闭环：真实 DeepSeek flash 模型接口（HTTP 200 / function calling）、真实模型意图路由接进主 Agent 图、
  40 样本真实模型 eval（非本地替代）、`verify_citations` 接课程 RAG 双重回查、异常报告写入接进主 Agent 图。
  新路由是真实 DeepSeek flash 模型，与 DSH 开发模型 HY4 不同。
- ❌ 仍阻断：真实 PostgreSQL 本机仍不可用（无 psql/Docker/psycopg/DSN、5432 未监听）；SQLite/SqliteSaver
  继续标 LOCAL SUBSTITUTE，不得冒充真实 PG E2E；真实授权教学资料（36,283 条待人工确认）、生产鉴权、
  真实前端、真实多模态异常、正式 ADR 未闭环。**仅 Mock 通过 ≠ 阶段验收通过**护栏不变；
  §7「六项真实运行验收」中真实 PG 事务/回滚、真实进程重启 Checkpoint 恢复两项仍未由真实 PG 验证。
- 三份 `docs/adr/candidate-adr-*.md` 仍「候选·未批准」；§10 争议项仍未由用户/ChatGPT 正式拍板。

### 12.4 复现命令（真实可执行）

```bash
.venv/Scripts/python.exe -m pytest tests/ -q -o addopts=""                 # 133 passed
.venv/Scripts/python.exe scripts/eval_intent_baseline.py                  # 确定性历史基线 0.9333
.venv/Scripts/python.exe scripts/eval_real_model.py --credential-file <本地已授权凭据>   # 真实模型 eval
.venv/Scripts/python.exe scripts/run_real_model_demo.py <本地已授权凭据>  # 真实模型 4 回合演示
```

---

**声明**：本节为 2026-11-08 08:00 实现后补记；所有「已跑/已通过」来自本轮真实命令输出。
真实模型路由与 40 样本评测已闭环，但真实 PostgreSQL 与真实授权教学资料仍未闭环，本地替代结果
不等于真实 PG 验收；不得据此宣布 Phase 01 真实验收通过。


---

## 13. 第五轮补记：多工具路由增强 + PG 方案 + 独立评测集 v2（m02481，2026-11-08 15:1x）

> **状态**：本节为第五轮实现后补记；§0–§11 为契约冻结规划基线，§12 为第四轮补记，均为历史快照。
> 当前实现 / 测试 / 评测一律以 `docs/HANDOFF.md` §9.9 与 `reports/phase-01/test-evidence/EVIDENCE-MANIFEST.md` §7 为准。
> 本节所有「已跑 / 已通过」来自本轮真实命令输出；不据此宣布 Phase 01 真实验收通过。

### 13.1 相对冻结契约的真实增量

| 项 | 第四轮（§12） | 第五轮 |
| --- | --- | --- |
| 模型路由 | 仅输出 5 个 Intent | `REQUEST_DIFFICULTY` 伪工具增加白名单参数 `write_kind/category/severity` → `route_meta.model_write`；**5 个冻结工具名 / 5 个 Intent / 7 个 state 字段 / 14 节点名全不变** |
| 写入触发 | CLI 预设 `--write-kind anomaly` | 新增 `--write-kind auto`：模型自然语言参数 → `node_exec_info.write_kind` → checkpoint → 4 个同名写节点 CALL 时分派；保留强制 anomaly 分支（探针依赖）与默认 difficulty 分支 |
| 全套单测 | 133 passed | **145 passed**（+12 `test_write_routing` stub 单测，零网络） |
| 真实模型评测 | 40 样本 v1（1.0） | 新增独立 56 样本 v2（方案 B 零触碰 v1）：LIVE `model_called=48` / `program_direct=8`、`intent_accuracy_model_only=0.9375`、3 个真实错例、`negative_safety_rate=0.9091`、只记基线不宣称 95% |
| PG | HALT-4 未闭环 | 新增 `docs/specs/phase-01-postgresql-integration-plan.md` 只读方案（NOT PERFORMED，consent-gated，不安装） |

### 13.2 三项关键设计（用户将来学习重点）

1. **零扩展分派**：模型写子类型不新增枚举 / 节点 / 顶层 state 字段，只落在第 7 字段 `node_exec_info` 并随 checkpoint 持久化；start/resume 是两个独立 OS 进程、resume 无 `--message`，决策必须可恢复读回。
2. **模型不碰写库 / 降级纪律**：模型只返回 Intent + 白名单净化后的 subtype；任何异常 / degraded / 非法 category / 未知值一律降级最保守 difficulty；`reporter_run_id` 取服务端 `state["training_run_id"]`、`class_id` 取 `TrustedContext.class_scope_ids[0]`；绝不因模型说 anomaly 绕过 `human_confirm`。
3. **可审计评测计数**：`model_called`（真正发出 chat/completions HTTP）与 `program_direct`（本地短路 / 前缀过滤 / offline stub）互斥全覆盖、和 == 样本数；准确率分母只取 model_called，program_direct 单列，负例安全率分母取全部负例；错例如实记为基线。

### 13.3 复现命令

```bash
.venv/Scripts/python.exe -m pytest tests/ -q -o addopts=""
.venv/Scripts/python.exe scripts/eval_real_model_v2.py --self-test --credential-file <本地已授权凭据>
.venv/Scripts/python.exe scripts/demo_anomaly_nl.py <本地已授权凭据>
```

**声明**：真实 PostgreSQL 与真实授权教学资料仍未闭环；SQLite/SqliteSaver 为 LOCAL SUBSTITUTE；
**仅 Mock/SQLite 通过 ≠ 阶段验收通过**；3 个负例错分是真实基线，不是「通过」。
---

## 14. 第六轮补记：安全护栏、三项误判根治、多轮真实测试、PG 前置（2026-11-08）

> 本节追加在第五轮 §13 之后，**不修改** §1–§13 的历史表述。
> 全部「已跑/已通过」来自真实命令输出；未运行项一律 NOT PERFORMED。

### 14.1 相对第五轮的 5 项真实增量

| # | 增量 | 落点 | 证据 |
| --- | --- | --- | --- |
| 1 | 程序级输入护栏（身份注入 / 非法参数 / 吐槽无写请求） | `src/agent/input_guard.py`（新增，纯函数） | `tests/unit/test_input_guard.py` 12 例；v3 回归块 12/12 |
| 2 | 服务端安全分级与升格（STOP/WARN、tier A/B、否定与抑制线索） | `src/agent/safety_screen.py`（新增，纯函数） | `tests/unit/test_safety_escalation.py` 10 例 |
| 3 | 写入子类型决策改为「先模型、再服务端关键词」，安全提示与写通道解耦 | `src/agent/write_router.py::derive_write_decision` | T-SAFE-1/2/6；真实多轮 T5 |
| 4 | Agent 多轮（同一 thread 的 `turn` 模式，跨进程） | `src/agent/runner.py`（`--mode turn`） | `scripts/demo_multi_turn.py` 6 进程；`tests/unit/test_multi_turn_agent.py` 6 例 |
| 5 | PostgreSQL 可移植前置 + 受限集成测试 marker | `_sqlite_only_args`、`PostgresSaver` 分支、`pytest.ini` | 真实 PG 四项仍 NOT PERFORMED（见 PG 方案 §8） |

### 14.2 三条不可让渡的约束（本轮真实验证过）

1. **模型永不直接写库**：模型只产出 `Intent` + 白名单子类型；写入仍由服务端持有 proposal，经 `interrupt` 人工确认后单事务提交。
2. **安全提示 ≠ 设备联锁**：文案含「请立即停止操作并联系现场教师」，并显式声明「不代表系统已为您停机或断电」；代码中不存在停机/断电调用。
3. **升格是单调的**：文本证据只能把记录从 `difficulty` 升到 `anomaly`，永不降级、永不改 `teacher_verified`、永不跳过确认。

### 14.3 复现命令（真实，非拟定）

```bash
.venv/Scripts/python.exe -m pytest tests/ -q -o addopts=""                          # 174 passed, 1 warning
.venv/Scripts/python.exe scripts/eval_real_model_v3.py --credential-file <本地已授权凭据>  # 53 样本 LIVE
.venv/Scripts/python.exe scripts/demo_multi_turn.py <本地已授权凭据>                # 6 进程 1 thread 真实多轮
```

**§14 声明**：本节是第六轮补记，不是「阶段验收通过」。真实 PostgreSQL、真实授权教学资料、真实多模态仍未闭环；
SQLite/SqliteSaver 仍为 LOCAL SUBSTITUTE；**仅 Mock/SQLite 通过 ≠ 阶段验收通过**；v3 的 4 个模糊输入错例是真实基线，不是「通过」。

---

## 15. 第七轮补记：教师侧安全优先队列 + HTTP 多轮（2026-11-08）

### 15.1 为什么加这一节

第六轮把「设备/安全异常」从学习困难里**升格**出来，但只解决了「写进哪条通道」。
如果教师端仍是按时间平铺的列表，一条 `severity=3` 的冒烟记录会排在几十条 `EQUIPMENT` 之后，
「优先提示现场教师」就只是文案。本轮补的是**读侧**：让最该被先看到的那条排在最上面。
同时 `/api/agent/turn` 之前只支持 `start` / `resume`，浏览器刷新或第二句话就得另开线程，
与「同一 thread 的上下文延续」不符；本轮加 `mode="turn"`，上下文仍由持久 checkpoint 承载。

### 15.2 契约增量（不新增数据库字段 / 不新增 Intent 枚举）

- `GET /api/anomaly/queue?class_id=<核心域班级 ID>`
  - 200：`{ok, count, queue[], priority_rule, note}`，`queue` 每项含
    `record_id / class_id / category / severity / severity_label / description / image_ref /`
    `status(=student_reported) / claim_status(=student_reported) / verified / reporter_hash / created_at`。
  - 403 `FAIL_AUTHZ`：非教师，或请求班级不在其作用域内（**不返回空列表、不伪造 404**）。
  - 排序：`category=SAFETY` 先 → `severity` 降序 → `created_at` 倒序 → `record_id` 稳定排序。
- `POST /api/agent/turn`：`mode` 合法值扩为 `start | turn | resume`；`turn` 必须复用同一 `thread_id`。
  响应新增 `write_kind` / `anomaly_report_count` / `anomaly_audit_count`。
- 不变量（仍然有效）：F09——`status` 永不因教师核验或本接口而改写；`verified` 只是「存在核验行」的只读投影。

### 15.3 正反路径

| 编号 | 场景 | 期望 |
| --- | --- | --- |
| Q-P1 | 教师查本班，存在 SAFETY/3 与 EQUIPMENT/3 | SAFETY/3 排第一，状态 `student_reported` |
| Q-N1 | 学生查本班 | 403 `FAIL_AUTHZ`，无任何记录正文 |
| Q-N2 | 教师查别班 | 403 `FAIL_AUTHZ`（不是空列表） |
| Q-P2 | 教师核验某条后再次查询 | `verified=true` 但 `status` 仍 `student_reported` |
| Q-N3 | 队列序列化结果 | 不含明文学生 ID，只含 `reporter_hash`（12 hex） |
| T-P1 | `start` 后同 thread `turn` | 第二条消息按新意图路由，业务库 0 写 |
| T-N1 | `mode="restart"` | 400 `FAIL_SCHEMA`，不静默当作 start |

### 15.4 真实证据

- `reports/phase-01/test-evidence/pytest-full-180.stdout.txt`：180 passed, 1 warning, EXIT=0（当时）；收尾追加 Q7/Q8 后复跑 `pytest-full-182.stdout.txt`：182 passed, 1 warning, EXIT=0。
- `reports/phase-01/test-evidence/http-multiturn-real-model-result.json`、`http-multiturn-real-model-trace.jsonl`：
  真实 DeepSeek flash × 6 次 HTTP × 1 thread，`all_checks_passed=true`，EXIT=0；教师队列 200、学生 403。
- 复现：`.venv/Scripts/python.exe -m pytest tests/unit/test_safety_queue.py -q -o addopts=""` → 8 passed（Q1–Q8）。

### 15.5 明确不在本轮做

- 不实现推送/短信/邮件通知：队列是**拉取式**，系统不会主动找人。
- 不做教师端核验写入界面（核验仍走既有 `verify_anomaly` / `verify_difficulty` 显式接口）。
- 不改 `status` 字段语义、不新增状态机、不做「自动确认」。

**§15 声明**：本节为第七轮补记，不是阶段验收通过。真实 PostgreSQL / 真实授权资料 / 真实多模态仍未闭环；
SQLite + SqliteSaver 仍是 LOCAL SUBSTITUTE；**仅 Mock/SQLite 通过 ≠ 阶段验收通过**。

### 15.6 收尾追加：默认路由的安全升格（同日）

15.1 只把升格写在真实模型分支，GUI 默认的 `DeterministicRouter` 走不到，导致默认页面上「设备异常上报」只得到 `UNKNOWN`。
现由服务端同一套有序规则在确定性分支补齐：`anomaly_service is not None` 时调用 `derive_write_decision(intent, meta=None, svc, msg)`，
产出 `write_kind` / `anomaly_payload`，必要时把 `intent` 改为 `REQUEST_DIFFICULTY`（`intent_override="SAFETY_KEYWORD"`）。
不变量不变：**仍须 `human_confirm`，仍由服务端持有 `reporter_run_id` 与班级**；`anomaly_service is None` 时行为逐字不变。
真实证据：Q7/Q8 两个 HTTP 用例 + `pytest-full-182.stdout.txt`（182 passed, EXIT=0）。


## 16. 第八轮补记：真实 AI 接入网页、教师安全处置、班级编号统一（m04212，2026-11-08）

### 16.1 本轮新增/变更的对外契约

| 契约 | 变化 | 兼容性 |
| --- | --- | --- |
| GET /api/health（未鉴权） | 新增 router_mode / router_is_local_substitute / rag_enabled / class_aliases / router_detail | 原有 5 键不变 |
| POST /api/agent/turn | 响应新增 router_mode / router_is_local_substitute / router_degraded / router_reason / route_meta / rag_enabled | 原有 20 键不变 |
| POST /api/anomaly/verify（新增） | 教师核验；写独立核验表 + 审计；不改报告 status；operation_id 幂等 | 新端点 |
| GET /api/anomaly/queue | 新增 class_aliases 字段；允许传任一同组班级编号 | 排序与字段不变 |
| JSON 写入模型 | **未新增 Intent 枚举值、未新增 state 字段、未新增节点**（仍 14 节点 / 5 Intent / 7 字段 state） | 完全兼容 |

### 16.2 「真实模型 vs 本地模拟」必须可判别（本轮新增的验收条件）

1. /api/health 未鉴权即可回答「当前跑的是什么」，前端首屏渲染徽章，不依赖任何一次 Agent 调用。
2. 真实模式必须给出 model_id 与 key_fingerprint（sha256 前 8 位），**任何响应与页面都不得含 sk- 前缀**。
3. `degraded=true` 时页面必须显示「真实模型接口本轮失败 → 已降级为本地规则，未伪造成功」，并显示原因码；不得展示为成功。
4. 本地模拟模式必须明说「所有回答都不是 AI 生成」。
5. 凭据仅由后端读取；前端不持有、不传递、不回显。

### 16.3 安全语义的不可退让条款（沿第七轮，本轮补核验）

- 危险描述必须给出「停止操作 + 联系现场教师」的文字提醒。
- **禁止**任何形式的「已通知教师 / 已停机 / 已断电 / 已完成处置 / 已自动处理」表述（演示脚本 T5_no_false_safety_claim 断言）。
- 教师核验只写独立核验表与审计行，报告 status 恒为 student_reported（F09）。
- 类别/严重度只允许**单调升格**（命中 tier A 硬事件时），不允许因模型判断而降级，不允许跳过 human_confirm。

### 16.4 班级编号规则（本轮收口）

- 唯一权威表：`src/api/classes.py::CLASS_GROUPS`，version=`class-aliases-v1`。
- 唯一解析函数：expand / expand_scope / to_business / to_core。**调用点禁止再写 if class_id == ...**。
- 别名不创造权限：expand_scope 只对原本已在 TrustedContext 作用域内的班级补同组别名。
- 未知编号原样透传，不猜、不模糊匹配。

### 16.5 不在本阶段做的功能（明确排除）

真实 PostgreSQL 验收、真实授权教学资料接入、生产级前端框架、推送/短信/大屏告警、真实视觉模型图像理解、向量检索与图片资产库、教师端之外的运营界面、模型训练。

### 16.6 本轮验收条件与真实结果

| 条件 | 结果 |
| --- | --- |
| 全套单测 EXIT=0 | 212 passed（含新增 30 例） |
| 真实模型网页端 5 类场景 | 6 次 HTTP 全 200，同一 thread，22/22 检查通过 |
| 高危异常队列置顶 | queue_top_is_safety=true（修复缺陷①后） |
| 检索未命中不虚构且给出口 | T2_grounded_or_honest=true / T2_no_fake_citation=true（修复缺陷②后） |
| 越权拒绝 | 学生 B 队列 403、学生核验 403，均 FAIL_AUTHZ |
| 密钥不出后端 | 页面/响应/Trace 复扫 sk- 命中 0，仅指纹 abb78adb |

---

## 17. 第九轮：真实 PostgreSQL 落地 + 学生/教师闭环 + 诚实能力说明（m04739）

> 本节记录相对 §16 的真实增量。**未新增 Intent 枚举值（仍 5）、未新增 FailCode（仍 10）、未新增 state 字段（仍 7）、未新增图节点（仍 14）**。

### 17.1 契约变化

| 项 | 变化 | 为什么不能更省 |
| --- | --- | --- |
| 持久层目标 | 新增 `src/persistence/target.py`：`V2_PG_CORE_DSN` / `V2_PG_BIZ_DSN` / `V2_PG_CKPT_DSN` 三变量独立生效，默认 SQLite | 硬编码 `sqlite:///` 遍布 4 处；要跑真实 PG 必须有唯一解析点，否则测试与运行时不一致 |
| Checkpoint | `make_checkpointer` 新增 PostgreSQL 分支（`PostgresSaver.from_conn_string` + 幂等 `setup()`） | HALT-4 要求证明 checkpoint 真的落在 PG；MemorySaver/SqliteSaver 都不构成该证据 |
| 新读端点 | `GET /api/my/records`（学生看自己的困难 + 教师反馈） | 学生端要看到「教师反馈」，但必须服务端映射 run，页面不能指定别人的 run |
| 教师写端点 | `POST /api/teacher/verify_difficulty` 的作用域解析改为 `_with_core_aliases(self._bctx(ctx))` | 核心域编号 `C1-SYN` 与业务域编号 `CLASS-SYN-BUS-1` 指同一个班，同一个权威表解决，不是特殊映射 |
| health 响应 | 删除 `router_detail.key_fingerprint`，新增 `model_role` / `model_role_note` / `persistence`；`db`/`checkpointer` 反映真实后端 | 未鉴权端点不应公开密钥指纹；也不能让人以为「所有内容由模型生成」 |
| agent turn 响应 | 新增 `retrieval_status` / `data_source` / `failure_kind` / `failure_reason` | `FailCode` 恰 10 值被 `test_T_U1` 锁死，无法新增枚举区分「检索没命中」与「路由失败」，只能在既有 state 字段里承载 |

### 17.2 检索未命中 ≠ 路由失败（第⑤条的形式化）

| `failure_kind` | 含义 | 错误码 | 学生看到的措辞 |
| --- | --- | --- | --- |
| （无） | 检索命中，引用已核验 | 无 | 「依据当前课次已授权资料：…」 |
| `RETRIEVAL_MISS` | 模型/路由正常，只是没有匹配的已授权片段 | `FAIL_LLM_ROUTE`（保留，不动） | 「资料检索未命中（没有匹配的已授权片段，未虚构来源）」；有任务书兜底时额外给第 N 步并注明「来源：当前课次任务书，不是检索到的资料片段」 |
| `ROUTER_DEGRADED` | 真实模型接口这一轮失败，已降级为本地规则 | `FAIL_LLM_ROUTE` | 「真实模型这一轮没有成功返回，系统已降级为本地规则，并且没有猜测你的意图。……可以重试一次，或改用页面上的固定按钮（不依赖模型）。」 |

### 17.3 安全边界不可退让（沿用 §16.3）

- 设备/人身安全描述一律先提示**停止操作 + 联系现场教师**，且明说「本条是文字提醒，不代表系统已为您停机或断电」。
- 系统**不会**自动通知教师、**不会**停机断电、**不会**完成安全处置；队列需教师主动刷新。
- 教师核验只写独立核验表 + 审计行；学生自报状态**永远是 `student_reported`**（F09）。
- 越权一律 `FAIL_AUTHZ`，不是空列表、不是伪造 404。

### 17.4 明确不在本阶段做的（沿用 §16.5）

生产级前端框架、推送/短信/大屏告警、真实视觉模型图像理解、向量检索与图片资产库、教师端之外的运营界面、模型训练、真实授权教学资料接入。

### 17.5 本节验收条件与真实结果

| 条件 | 结果 |
| --- | --- |
| 默认全套单测 EXIT=0 | **223 passed, 9 skipped**（9 skipped = 未设 `V2_PG_*` 时的真实 PG 门控） |
| 真实 PostgreSQL 集成 | **9 passed**（PG1–PG9，含两进程共用 PG Checkpoint） |
| 端到端真机演示 | **59/59 检查通过**（真实 flash 6 轮 + 教师核验 + 越权 + 降级 + Trace 隐私） |
| 学生能看到教师反馈且状态不被改写 | `teacher_feedback` 出现，`status` 仍 `student_reported` |
| 未鉴权端点不泄露密钥 | `/api/health` 无 `key_fingerprint`，页面无 `sk-` |
| 检索未命中不冒充路由失败 | `failure_kind=RETRIEVAL_MISS` 且回答含「不是路由失败」说明 |
| 真实模型接口失败不伪装成功 | 坏端点服务器返回 `router_degraded=True` + 诚实降级文案 + 0 写入 |

### 17.6 相对 §16 仍然缺什么

- 真实 PG 只覆盖 9 个集成用例；默认运行仍是 SQLite 本地替代。
- PG 不是 Windows 服务、不开机自启，重启后需手动 `D:/pg/start_pg.bat`。
- `langgraph 0.2.76` 与 `langgraph-checkpoint-postgres 2.0.25` 版本不匹配，PG8 触发 `DeprecationWarning`，本轮未升级（怕破 223 基线）。
- 真实授权教学资料仍未接入（36,283 条全部 `authorization_status=待人工确认`）。
- **仅 Mock/SQLite 通过 ≠ 阶段验收通过。**
