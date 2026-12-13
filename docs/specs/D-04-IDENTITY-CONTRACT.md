# D-04 身份入口契约（IDENTITY ENTRY CONTRACT）

- 任务：V2-D04-AUTH-RBAC
- 状态：**冻结 v1**（Lead 维护；A/B/C 共同遵守）
- 配套：`D-04-ARCHITECTURE-AUDIT.md`（现状审计）

---

## 0. 一句话

**全系统只有一个地方把「HTTP 请求」变成「身份」——`V2Application.resolve()`。
本轮只换它的实现，不动它的输出类型（`TrustedContext`）。**

---

## 1. 改造前后对比

```text
改造前（D-03）:
  X-Session-Token: demo-teacher-1
        │
        ▼
  DEMO_SESSIONS dict.get(token)      ← 硬编码，可猜、无密码、无过期、无撤销
        │
        ▼
  TrustedContext(user_id, role, tenant_id, class_scope_ids, trace, req)
        │
        ▼
  160 处业务消费点（不改）

改造后（D-04）:
  X-Session-Token: <32字节随机不透明串>
        │
        ▼
  sha256(token) → auth_sessions 行
        │  校验：存在 / 未过期 / 未撤销 / 账号未禁用
        ▼
  users 行（role, tenant_id, account_status）
        │
        ▼
  enrollments 行（该用户的班级集合，role 区分 student/teacher）
        │
        ▼
  TrustedContext(...)   ← 类型完全不变
        │
        ▼
  160 处业务消费点（零改动）
```

---

## 2. 模式矩阵（冻结）

| `V2_AUTH_MODE` | `V2_ENV` | 身份源 | `/api/auth/login` | 说明 |
|---|---|---|---|---|
| 未设置（默认） | 任意 | **real** | 可用 | 安全默认 |
| `real` | 任意 | users + auth_sessions | 可用 | 生产模式 |
| `demo` | 非 production | DEMO_SESSIONS | **400**（不支持密码登录） | 仅本地/CI |
| `demo` | `production`/`prod` | — | — | **启动即抛 AuthConfigError** |
| 任意非法值 | 任意 | — | — | **启动即抛 AuthConfigError** |

**为什么 demo 模式下 `/api/auth/login` 返回 400 而不是也走真实认证**：
两套身份源并行会让「我现在到底是谁」变得不可判定，也让审计对不上账。
demo 模式就是 demo 模式，不提供第二身份源。

---

## 3. HTTP 契约

### 3.1 登录

```http
POST /api/auth/login
Content-Type: application/json

{"username": "teacher_a", "password": "..."}
```

成功 `200`：

```json
{
  "ok": true,
  "token": "<不透明随机串（43 字符，256bit 熵）>",
  "token_type": "opaque",
  "session_id": "SES-3bae7610422742cf",
  "expires_at": "2026-11-13T08:00:00+00:00",
  "header": "X-Session-Token",
  "identity": {
    "user_id": "U-TEACH-A",
    "username": "teacher_a",
    "user_hash": "f6272025b60e",
    "role": "teacher",
    "tenant_id": "TEN-SYN",
    "class_scope_ids": ["C1-SYN"],
    "display_name": ""
  },
  "user": { "...与 identity 完全相同的对象..." }
}
```

> **`identity` 与 `user` 是同一份数据的两个键**，内容逐字段相同。
> 同时提供是因为两类消费者都已存在（前端页面用 `identity`，独立验收脚本用 `user`），
> 二者指向同一个 dict，不可能分叉。
>
> **为什么登录响应可以给 `user_id`/`username` 而其它接口只给 `user_hash`**：
> 脱敏的目的是"不要把**别人**的学号暴露给我"；登录响应的接收者就是**本人**
> （他刚输入了自己的用户名密码）。此时藏起 username 没有安全收益，
> 却会让前端无法显示"你好，teacher_a"、也无法刷新后恢复界面。
> 仍然绝不返回 password_hash、KDF 哈希片段、明文密码。

**字段说明**：

| 字段 | 说明 |
|---|---|
| `token` | 会话凭据。客户端放进 `X-Session-Token` 头。**只在登录响应出现一次** |
| `header` | 显式告诉客户端该把 token 放在哪个头（避免客户端猜错） |
| `session_id` | 会话标识，**不是凭据**，可用于排障与"当前登录设备"展示 |
| `identity` | 脱敏身份视图（`ctx.masked()` 同源）。**不含明文 user_id**，只给 `user_hash` |

> **v1 更正**：v1 原写嵌套 `user`/`session.token`。实际实现取顶层 `token`
> 更直接（登录响应唯一目的就是交付凭据，多一层嵌套只增加客户端出错面），
> 且 `identity` 直接用 `ctx.masked()` 保证脱敏口径与其它接口完全一致。
> 契约已按实现更正。

**禁止出现**：`password_hash`、任何 `$argon2id$`/`$scrypt$` 片段、明文密码回显。

失败（统一，不泄露用户是否存在）：

```http
401  {"ok": false, "fail_code": "FAIL_AUTHZ", "message": "invalid username or password"}
```

> **口径说明**：本项目 FailCode 只有 10 个值且冻结，没有 `FAIL_UNAUTHENTICATED`。
> 因此认证失败复用 `FAIL_AUTHZ`。HTTP 状态码用 **401**（比 403 更准确），
> 由 auth 路由自行返回，不走 `STATUS_BY_FAIL` 的 403 映射。

### 3.2 登出

```http
POST /api/auth/logout
X-Session-Token: <token>
```

- 撤销该会话；后续用同一 token 的请求立即 401
- **幂等**：token 已失效/不存在也返回 200，不报错
- 写审计 `AUTH_LOGOUT`

### 3.3 当前身份

```http
GET /api/auth/me
X-Session-Token: <token>
```

返回当前 `ctx` 的脱敏视图（`ctx.masked()`）+ username + account_status。
**不含** token、不含 password_hash。

### 3.4 会话承载方式（决定）

**采用 `X-Session-Token` 请求头（Bearer 风格）**，理由：

| 方案 | 判断 |
|---|---|
| **请求头 token**（采用） | 与现有 16 处前端 fetch 完全兼容、零改动；无 CSRF 面（浏览器不会自动附带）；测试脚本简单 |
| HttpOnly Cookie | 更防 XSS 窃取，但需要 CSRF 防护 + 前端所有 fetch 加 credentials + 跨域处理 |

**CSRF 说明**：因为不依赖 Cookie，浏览器不会"自动带上"身份，
跨站请求无法携带 token，**天然免疫 CSRF**。
若将来要加 Cookie 支持，必须同时加 SameSite=Lax + 双提交 token，并在此文档升版本。

**XSS 说明**：token 存在 JS 变量里，XSS 可窃取。缓解措施：内容全部经 `esc()` 转义、
响应头 `Content-Type: application/json`、不把 token 写入 DOM。
这是已知残余风险，记入 SECURITY-REVIEW。

---

## 4. 数据模型（冻结）

### 4.1 `users`

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | int | PK | — |
| `user_id` | str(64) | **UNIQUE** NOT NULL | 业务主键 `U-*` |
| `username` | str(64) | **UNIQUE** NOT NULL | 登录名，大小写敏感 |
| `password_hash` | str(255) | NOT NULL | `$argon2id$...` 或 `$scrypt$...` |
| `role` | str(32) | NOT NULL | `student`/`teacher`/`admin` |
| `status` | str(32) | NOT NULL default `active` | `active`/`disabled`（**列名以实现为准**；v1 原写 account_status，已按实际实现更正）。辅助方法 `UserRow.is_active()`。注意与 `enrollments.role` 区分 |
| `tenant_id` | str(64) | NOT NULL | — |
| `created_at` | str(32) | NOT NULL | UTC ISO |
| `updated_at` | str(32) | NOT NULL | UTC ISO |

### 4.2 `auth_sessions`

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | int | PK | — |
| `session_id` | str(64) | UNIQUE | `SESS-*` |
| `token_hash` | str(64) | **UNIQUE** NOT NULL | token 的 sha256（**绝不存明文 token**） |
| `user_id` | str(64) | NOT NULL | — |
| `tenant_id` | str(64) | NOT NULL | — |
| `role` | str(32) | NOT NULL | 登录时的角色快照 |
| `created_at` | str(32) | NOT NULL | — |
| `expires_at` | str(32) | NOT NULL | UTC ISO |
| `revoked_at` | str(32) | NULL | 登出/撤销时间 |
| `revoke_reason` | str(64) | NULL | `logout`/`disabled`/`admin`/`rotate` |
| `last_seen_at` | str(32) | NULL | 可选活动时间 |

**索引**：`ix_auth_session_user(user_id)`、`ix_auth_session_exp(expires_at)`

### 4.3 `auth_login_attempts`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | int PK | — |
| `username` | str(64) | 尝试的用户名（**不存密码**） |
| `attempted_at` | str(32) | UTC ISO |
| `success` | int(0/1) | 是否成功 |
| `ip_digest` | str(32) | IP 的 sha256 前缀（不存原始 IP，最小化） |

**索引**：`ix_attempt_user_time(username, attempted_at)`

### 4.4 班级关系：**复用 `enrollments`**

```sql
-- 学生归属
SELECT class_id FROM enrollments WHERE user_id=? AND role='student';
-- 教师授权
SELECT class_id FROM enrollments WHERE user_id=? AND role='teacher';
```

**不新建 `teacher_class_memberships`**（见 ADR-D04-1）。

---

## 5. 权限判定顺序（全接口统一，冻结）

```text
1. 解析身份         无有效会话 -> 401 FAIL_AUTHZ
2. 请求体身份字段   出现 user_id/role/tenant_id/class_scope_ids -> 400 FAIL_SCHEMA
3. 角色校验         学生调教师接口 -> 403 FAIL_AUTHZ
4. 班级归属         目标 class 不在 ctx.class_scope_ids -> 403 FAIL_AUTHZ
5. 数据所有权       资源 user_id != ctx.user_id（且非教师/管理员） -> 403
6. 业务状态         例如 claim.status != 'submitted' -> 409 或业务码
```

**顺序即契约**：第 1 步最优先（否则会泄露资源是否存在），
第 3 步先于第 4 步（"你不是教师"与"你没这个班"是两件事），
**跨班一律 403，绝不退化成 404**。

---

## 6. 兼容性保证

| 契约 | 保证方式 |
|---|---|
| `TrustedContext` 字段 | 不改 `src/contracts/identity.py` |
| `FailCode` 10 值 | 不新增；认证失败复用 `FAIL_AUTHZ` |
| `IDENTITY_FIELDS` | 不改集合（`class_id` 不在其中，见 D-03 契约 v1.1） |
| `X-Session-Token` 头 | 不改名，前端 16 处 fetch 零改动 |
| AgentState 7 字段 | 不碰 `src/agent/state.py` |
| `citation_only` | 不碰任何 RAG 配置 |
| F09 | 不碰 `src/business/*` |
| 幂等 operation_id | 不碰 `tasks/*` |

---

## 7. 给三个 Agent 的接口约定

| 提供方 | 符号 | 使用方 |
|---|---|---|
| A | `AuthService(session_factory)` | Lead（resolve）、B（revoke_all_for_user） |
| A | `AuthService.login(username, password, *, now=None) -> LoginResult` | auth 路由 |
| A | `AuthService.validate(token, *, now=None) -> ValidatedSession \| None` | Lead（resolve） |
| A | `AuthService.logout(token, *, now=None)` | auth 路由 |
| A | `AuthService.revoke_all_for_user(user_id, *, now=None) -> int` | B（禁用账号）、CLI |
| B | `resolve_class_scope(session, user) -> List[str]` | Lead（resolve） |
| B | `build_trusted_context(session, user, trace_id, request_id) -> TrustedContext` | Lead（resolve） |
| B | `seed_test_identities(session)` | C（E2E 夹具）、Lead（集成测试） |

**`ValidatedSession` 必须至少包含**：`user_id, username, role, tenant_id, class_scope_ids`。

### 7.1 授权作用域**只有一个推导点**（ADR-D04-8，关键）

```text
users.role ──┐
             ├──► resolve_class_scope(session, user) ──► class_scope_ids ──► TrustedContext
enrollments ─┘     （src/auth/rbac.py，唯一授权推导点）
```

**裁定**：`V2Application.resolve()` **只**调用
`rbac.build_trusted_context(session, user, trace_id, request_id)`，
由它内部查 `enrollments` 并按 role 过滤。

`AuthService._class_scope()`（Agent A 的实现）**保留**，但**仅用于
Principal 的展示与日志**，**不作为授权依据**。

**为什么必须这样（真实起因）**：实现初期出现了两份作用域推导：

| 实现 | 口径 |
|---|---|
| `AuthService._class_scope` | `SELECT class_id FROM enrollments WHERE user_id=?`（**不分 role**） |
| `rbac.resolve_class_scope` | teacher 读 `role='teacher'`；student 读 `role='student'`（**按 role 过滤**） |

正常数据下两者结果相同（`UNIQUE(user_id, class_id)` 保证一人一班一角色），
但若出现"某用户在 C1 是学生、在 C2 是教师"的错配，
**A 的口径会把 C1 也给成教师视图**（`ctx.is_teacher()` 为真 + C1 在 scope 内）。

这不是当前数据能触发的漏洞，但它证明了一件事：
> **两份实现在今天结果相同，不代表明天也相同；而分叉的那天，两边都不会报错。**

因此本轮把它定为架构规则并写入 ADR：**身份→权限的推导只能有一处**。

**验证要求**：必须有一个测试构造上述错配数据，断言
`build_trusted_context` 给出的 scope **只含 C2**（Teacher 对应的班），不含 C1。

---

## 8. 版本

| 版本 | 日期 | 变更 |
|---|---|---|
| v1 | 2026-11-13 | 冻结：双模式 + 3 张新表 + 6 步判定顺序 + 请求头 token |
