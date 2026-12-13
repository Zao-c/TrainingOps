# V2-D05 认证契约（D-06 前端正式登录页必须遵守）

> 维护：Agent C（V2-D05 独立安全验收）。状态：**冻结给 D-06 使用**。
> 上游契约：docs/specs/D-04-IDENTITY-CONTRACT.md（TrustedContext 七字段、
> FailCode 十值、real 默认 / demo 显式 / 生产禁 demo、rbac 单一授权推导点）
> **全部保持不变**。本文件只增补「浏览器如何携带会话」与「登录限流」两部分。

---

## 1. 一句话结论

**浏览器正式登录用 HttpOnly+Secure+SameSite=Strict Cookie + CSRF 双提交；
CLI / 自动化 / 旧 E2E 继续用 X-Session-Token Header，不需要 CSRF。**
两套路径由「请求是否带会话 Cookie」严格区分，**不存在任选其一绕过 CSRF 的入口**。

---

## 2. 认证模式隔离（不变，D-04 契约）

| 模式 | 开启方式 | 生产环境 | 密码登录 | 会话 Cookie |
|---|---|---|---|---|
| real（默认） | 不设 V2_AUTH_MODE 或显式 =real | 允许 | 支持 | **下发**（浏览器路径） |
| demo | 显式 V2_AUTH_MODE=demo 且非生产 | **启动即失败**（AuthConfigError） | 拒绝（400 FAIL_SCHEMA） | **不下发** |

* 默认拒绝：不设环境变量 = real，绝不悄悄退化成演示身份。
* V2_ENV=production/prod/live + V2_AUTH_MODE=demo -> 构造 V2Application 时抛
  AuthConfigError，进程起不来（fail fast）。
* 演示会话选择器页面（/ , /teacher, /main）仍用 demo 模式 + Header Token，
  属于**本地演示路径**，不是 D-06 的正式登录页。
* 测试进程 tests/conftest.py 固定 V2_AUTH_MODE=demo（既有 1697 测试的保护），
  这不放宽生产。

---

## 3. 会话承载白名单（D-06 必须按此实现）

### 3.1 浏览器正式登录路径（D-06 目标）

POST /api/auth/login   {username, password}
  -> 200 {token, token_type, session_id, expires_at, header, identity, user}
     Set-Cookie: v2_session=<opaque>; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=<TTL>
     Set-Cookie: v2_csrf=<random>;    Path=/; Secure; SameSite=Strict; Max-Age=<TTL>

| Cookie | HttpOnly | Secure | SameSite | 用途 |
|---|---|---|---|---|
| v2_session | **是** | 是 | Strict | 会话 token。**JS 读不到** -> XSS 偷不走 |
| v2_csrf | **否** | 是 | Strict | CSRF 双提交令牌，JS 需读出放进 X-CSRF-Token |

浏览器后续请求规则：

1. **身份只从 v2_session Cookie 取**。带 Cookie 时 resolve() **忽略**
   X-Session-Token —— 防止「用 Cookie 身份 + 用 Header 假装非浏览器」绕过 CSRF。
2. **所有非安全方法**（POST/PUT/PATCH/DELETE）必须带请求头
   X-CSRF-Token: <v2_csrf 的值>，服务端用 hmac.compare_digest 常量时间比较；
   缺失或不一致 -> 403 FAIL_AUTHZ，不执行任何业务逻辑。
3. **安全方法**（GET/HEAD/OPTIONS）不要求 CSRF（Cookie 仍自动携带供鉴权）。
4. fetch 必须 credentials: 'same-origin'（同源，SameSite=Strict 已挡跨站）。
5. **登出**：POST /api/auth/logout 幂等，响应把两个 Cookie Max-Age=0 立即过期。
   logout 在身份解析之前处理（已撤销的 token 再登出仍 200），天然无需 CSRF 前置；
   D-06 仍应带 X-CSRF-Token 保持一致。
6. **登录**本身没有 Cookie，不走 CSRF 前置校验。

> D-06 注意：token 明文仍出现在 login 响应体 token 字段（供 Header 客户端），
> **浏览器前端不应把它存进 localStorage / JS 变量**，直接用 HttpOnly Cookie 即可；
> 刷新后调 GET /api/auth/me 恢复界面状态。这是 R-2 修复的核心（D-04 把 token
> 放 JS 变量，XSS 可窃取）。

### 3.2 非浏览器客户端路径（保留兼容，**不要求 CSRF**）

白名单（继续用 X-Session-Token）：

* src/auth/cli.py 与账号管理 CLI；
* 自动化脚本 / CI / scripts/d05_* / E2E 脚本；
* 服务间调用、curl、旧 D-01/D-03 E2E（显式声明 demo 或 real + Header）；
* 任何**不带** v2_session Cookie 的请求。

这类请求识别条件：无 v2_session Cookie 且 有 X-Session-Token。
自定义 Header 跨站不会被浏览器自动附加，**天然无 CSRF 面**，因此不校验 CSRF。
resolve() 对它们走 auth_service.validate(token)，与 D-04 逐字一致。

### 3.3 两套并存的不可绕过性（机械保证）

| 请求特征 | 判定路径 | 身份来源 | CSRF |
|---|---|---|---|
| 有 v2_session Cookie | **浏览器** | 仅 Cookie（忽略 Header） | 非安全方法**必须** |
| 无 Cookie + 有 X-Session-Token | Header 客户端 | Header | 不需要 |
| 无 Cookie + 无 Header | 无身份 | — | 401（缺凭据） |
| 有 Cookie + 有 Header | **浏览器** | 仅 Cookie | **必须**（Header 不能豁免） |

最后一行是关键：带 Cookie 的请求即使用合法 Header Token 也仍被 CSRF 拦截
（真实 HTTP 已验证：B3 步骤 403）。不存在「任选其一即可绕过」的组合。

### 3.4 demo 模式例外

demo 模式下 resolve() 仍只认 X-Session-Token（DEMO_SESSIONS 常量表），
**不下发、不读取** v2_session Cookie。既有 1697 测试与演示页面行为逐字不变。
D-06 的正式登录页**不应**在 demo 模式启用 Cookie 流程（demo 无密码登录）。

---

## 4. 登录限流契约（R-1 整改）

### 4.1 双层判定（服务端时钟，自动过期，无手工解锁）

| 层 | 主键 | 触发 | 后果 | 过期 |
|---|---|---|---|---|
| 来源级 | (username, 来源桶) | 同来源窗口内**连续**失败 >= max_failed_attempts(5) | 只锁**该来源** | lock_window_seconds(300s) 后自动解锁 |
| 账号级 | username | 窗口内失败 >= V2_AUTH_GLOBAL_FAILED_THRESHOLD(20) **且** 来自 >=2 个来源桶 | 账号短冷却 | V2_AUTH_GLOBAL_COOLDOWN_SECONDS(60s) 后自动过期 |

* **来源桶**：client_hint 归一化（去端口 / 代理链首跳 / 小写），空值折叠为
  unknown。落库存 sha256(来源)[:16] 摘要，**不存明文 IP**（PII）。
  make_server 把真实 client_address[0] 注入 X-V2-Peer；默认**不信任**
  X-Forwarded-For（仅在受信任反代部署且反代覆盖该头时才启用）。
* **单来源永远不触发账号级冷却**：否则等于把 R-1「锁死合法用户」漏洞从
  username 维度改成阈值维度重新引入。攻击者来源被锁，合法用户换来源 +
  正确密码**立即登录成功**（真实 service 验证 A2）。
* 成功登录清零**本来源**连续失败计数；别的来源的失败不受影响。
* 所有限制都基于服务端绝对时间自动过期，**没有永久锁定、没有管理员解锁状态**。

### 4.2 防用户枚举（不变）

账号不存在 / 密码错 / 账号禁用 / 来源锁定 / 账号冷却 -> 对外**完全一致**：
401 FAIL_AUTHZ + "invalid username or password"（HTTP 401，fail_code 仍复用
冻结的 10 值之一 FAIL_AUTHZ）。内部 reason 只写 auth_login_attempts 与
audit_records，绝不进响应体。被锁定/冷却路径仍跑一次假哈希，保持时序同阶。

### 4.3 审计（保留）

每次登录尝试写 auth_login_attempts（含来源摘要、reason、succeeded）；
每次失败写 audit_records.action = AUTH_LOGIN_FAILED，成功 AUTH_LOGIN，
登出 AUTH_LOGOUT，批量撤销 AUTH_SESSION_REVOKED:<reason>。
actor_hash = sha256(user_id)[:12]，不落明文 user_id。

### 4.4 新增环境变量（追加，不改既有默认值）

| 变量 | 默认 | 范围 | 说明 |
|---|---|---|---|
| V2_AUTH_GLOBAL_FAILED_THRESHOLD | 20 | 2-1000 | 账号级冷却的失败阈值 |
| V2_AUTH_GLOBAL_COOLDOWN_SECONDS | 60 | 10-600 | 账号级冷却秒数 |
| V2_AUTH_THROTTLE_LOG_SOURCES | 1 | 0/1 | 是否记录来源摘要日志 |

既有 V2_AUTH_MAX_FAILED_ATTEMPTS=5 / V2_AUTH_LOCK_WINDOW_SECONDS=300 /
V2_AUTH_SESSION_TTL_SECONDS=28800 默认值**未改**（D-04 单测依赖）。

---

## 5. 安全响应头（所有响应）

| 头 | 值 |
|---|---|
| Content-Security-Policy | default-src 'self'; script-src 'self' 'nonce-<每响应随机>'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self' |
| X-Content-Type-Options | nosniff |
| X-Frame-Options | DENY |
| Referrer-Policy | no-referrer |
| Cache-Control | no-store（token/身份响应绝不缓存） |

* script-src **不含** unsafe-inline / unsafe-eval；HTML 内联 <script> 由服务端
  注入每响应随机 nonce，与 CSP 一致（真实 HTTP 已验证）。
* style-src 的 unsafe-inline 是**唯一例外**：页面用内联 <style>，不执行脚本、
  无 XSS 面。D-06 若把样式外链化，应把它去掉。
* 页面 esc() / esc3() / dashEsc() 已补双引号与单引号转义，动态拼 innerHTML
  前必须调用（输出编码）。
* Secure Cookie 要求 HTTPS：本地 loopback 用 http.client 验证时浏览器不会
  发送 Secure Cookie（这是预期）；**生产必须经 TLS 反代**，否则 Cookie 不会被回传。
  D-06 部署务必确认 HTTPS（D-05 部署文档/Agent B 负责）。

---

## 6. D-06 实现清单（逐条可验收）

1. 登录页 POST /api/auth/login，credentials: 'same-origin'；
   **不**把响应里的 token 写入 localStorage / JS 变量。
2. 所有 fetch 对非安全方法从 v2_csrf Cookie 读值放 X-CSRF-Token 头。
3. 刷新后调 GET /api/auth/me 恢复身份；401 -> 跳登录页。
4. 登出 POST /api/auth/logout，清 Cookie（服务端已下发 Max-Age=0）。
5. 不实现「Header Token 也能当浏览器会话」的旁路；那是 CLI/自动化专属。
6. 生产走 HTTPS（Secure Cookie 前置条件），CSP nonce 由服务端注入，前端不假设
   可以内联 <script> 而不带 nonce。
7. 不新增 FailCode、不改 TrustedContext 七字段、不改 rbac 单一授权推导点。

---

## 7. 证据索引

| 证据 | 路径 |
|---|---|
| R-1 单测（10 passed） | tests/unit/test_d05_r1_throttle.py / reports/d05/sec_r1_unit.log |
| R-2 单测（11 passed） | tests/unit/test_d05_r2_session.py / reports/d05/sec_r2_unit.log |
| 真实 loopback HTTP E2E（18/18） | reports/d05/e2e_http_verify.py / reports/d05/e2e_http_evidence.jsonl / reports/d05/e2e_http_summary.json |
| D-04 定向回归（114 passed） | reports/d05/sec_r2_d04_regression.log |
| 最终定向回归（66 passed） | reports/d05/sec_final_targeted.log |
| 独立安全审查 | docs/D-05-SECURITY-REVIEW.md |
| 黑盒 E2E 报告 | docs/D-05-E2E-REPORT.md |

---

## 8. NOT PERFORMED（如实标注）

* 真实浏览器 DOM / 真实 XSS 注入执行（仅做 CSP/nonce/输出编码与 HTTP 头验证）；
* 生产 TLS 反代下的 Secure Cookie 端到端（本机无 HTTPS 终结，标记前置条件）；
* 真实 PostgreSQL 下的登录限流并发（Agent A 的 PG 集成测试覆盖 DB 可靠性，
  R-1 分层限流在 SQLite :memory: 与真实 HTTP/SQLite 文件验证）；
* 多实例共享同一 PG 的身份一致性：见 docs/D-05-E2E-REPORT.md §多实例。
