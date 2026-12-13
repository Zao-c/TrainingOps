# 架构与数据流

本文件描述仓库当前的**真实装配**：每一层都能在源码里对应到一个模块。
标注为"本地替代"的部分，是为了在单机演示与测评中用可复现的实现替代外部
依赖，不能当作生产证据。

## 分层

```text
web/ (React + Ant Design)
   │  HTTP
src/api/            app.py 装配 + 路由，http_session.py 会话/CSRF/CSP
   │
src/agent/          LangGraph 编排、意图路由、答案组装、出站门禁
   ├─ src/rag/      检索与证据选择（真实库 / 合成语料两种实现）
   ├─ src/teaching/ 课次、课件、课堂答疑的授权读取
   ├─ src/tasks/    任务版本冻结、领取、提交、教师审阅
   └─ src/vision/   亮度预处理 → OCR-First → VLM 级联
   │
src/persistence/    SQLAlchemy 模型 + Alembic 迁移 + 目标库解析
src/contracts/      冻结契约：FailCode、Intent、TrustedContext、ID 规则
```

依赖方向是单向的：`src/` 不反向依赖 `scripts/`，`src/vision/` 不在导入期
依赖 `src/agent/`。需要跨层调用时用**调用点延迟导入**，避免循环依赖。

## 一次学生提问的完整数据流

1. **身份**：请求进入 `src/api/app.py`，会话解析交给
   `src/api/http_session.py`（浏览器走 Cookie + CSRF，CLI 走
   `X-Session-Token`），产出 `TrustedContext`。请求体里出现任何身份字段直接
   拒绝（`IDENTITY_FIELDS`）。
2. **意图**：`src/agent/model_router.py` 决定意图。未配置凭据时用确定性
   关键词路由；配置后走远端模型，但只能输出 5 个冻结的 `Intent` 值之一。
3. **出站门禁**：任何发往远端模型的请求，无论哪个通道，都先经过
   `check_outbound_policy()`。默认拒绝，调用方必须显式声明已授权；离线总闸
   （`TO_OFFLINE_ONLY`）与累计预算闸（`TO_MAX_BUDGET_TOKENS`）也在这里。
4. **检索**：`src/rag/` 按授权范围检索。真实库实现在 SQL 层就卡死
   `sensitive_status='SAFE'`、`extract_status='indexed'` 与授权来源根，
   属于"先过滤再排序"。
5. **证据校验**：候选引用由 `verify_citations()` 独立回查，伪造或不存在的
   chunk_id 一律无法通过。
6. **作答**：`src/agent/nodes.py` 按答案模式组装。默认 `citation_only` 只列
   出处；`grounded` 走抽取式生成；课件通道由服务端渲染模型选中的原文行，
   模型不参与措辞。
7. **写入**：任何写操作都需要人工确认 + 数据库事务；服务端持有事务与身份
   字段，模型只能提交白名单参数。

## 记忆与持久化

- **业务事实**：PostgreSQL 追加式不可变账本，触发器阻断 `UPDATE` /
  `DELETE` / `TRUNCATE`。未配置 `V2_PG_*` 时退回 SQLite 文件，
  按"本地替代"口径表述。
- **会话状态**：LangGraph Checkpointer。默认 `SqliteSaver`，支持按线程 TTL
  清理，并自动跳过待人工确认的 `__interrupt__` 线程。
- **对话记忆**：AutoDream 按双时间窗离线压缩历史，剪枝已解决卡点；跨用户
  隔离由键设计保证，不依赖调用方自觉。

## 视觉排障

`src/vision/` 的级联顺序是：亮度与质量前置校验 → OCR-First → 只在必要时
调用 VLM。质量不合格的图片直接判 `needs_retake`，不消耗模型调用。VLM 通道
同样受出站门禁约束，未授权时零网络传输，并在响应里如实标记"没人看过这张
图"，而不是伪装成一次成功抽取。

## 已知边界（不是待办清单，是当前事实）

- 前端是演示工作台，生产级多租户接入需在网关层替换可信身份源。
- 真实图片语义索引与逐班课程授权映射尚未闭环。
- 教师自编课件默认未做敏感检查，因此**不允许**发往外部模型
  （见 `docs/SECURITY.md`）。
