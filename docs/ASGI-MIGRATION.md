# ASGI 入口迁移（第一阶段）

## 使用方式

安装项目 requirements.txt 依赖，使用既有演示数据或 PostgreSQL 配置，以独立端口启动：

```bash
python scripts/run_demo.py --transport asgi --port 8766 --db var/demo/core.db --ckpt var/demo/ckpt.db --trace var/demo/trace.jsonl --rag-source none
```

访问 /healthz、/readyz 和 /app/learn；模型配置与原启动参数一致。浏览器写操作沿用现有 CSRF 校验，登出沿用现有幂等契约。对照运行应使用独立演示数据库及 trace 路径，避免两个服务同时修改测试数据。旧入口仍为默认值（--transport legacy），Docker CMD 暂时保持原状，待完整验收后切换。

## 边界

FastAPI 挂载薄 ASGI 适配器。业务调用复用 V2Application.dispatch，在同一次线程池调用中完成身份解析、权限、事务、业务响应与 pending Cookie 读取。异步 event loop 负责读写传输，现有同步 SQLAlchemy 与 Agent 不直接在 event loop 上运行。

- 请求体有绝对读取期限（默认 30 秒），普通 JSON 及图片请求沿用现有路由对应的大小限制；校验声明长度和实际数据，拒绝不完整请求及不支持的 Transfer-Encoding，断开连接前不执行业务。HTTP parser 可能更早拒绝非法请求。
- 保留原始路径、查询串、重复 Set-Cookie、HEAD 内容长度及安全头；拒绝重复认证头，合并分片 Cookie。
- Uvicorn 固定单进程、128 并发限制、5 秒 keep-alive、禁用代理头重写及访问日志。应用业务时间与连接头读取时间需要独立网关治理；线程内执行不会因客户端断开而自动回滚。
- 当前挂载的是既有手工路由，OpenAPI 尚不能准确描述其全部契约，故关闭自动文档入口；后续逐域迁移到显式 FastAPI route 与 Pydantic schema 时再启用。
- 多进程共享预算、checkpoint 锁与文件 trace 需要专项验证；此阶段保持单实例装配。

## 验收与后续

现有 CI 的 SQLite 集成目录自动执行新增测试，覆盖传输输入、断连、超时、Cookie/CSRF、探针、前端路由、线程池隔离及真实 Uvicorn TCP 冒烟。正式切换需另跑 PG + 三角色浏览器 E2E、并发基线对照、反向代理/TLS 及恢复演练，再更新 Docker 默认入口。

建议后续按身份、教学、实训、资源、运营逐步迁移；每次以 HTTP 契约金标验证行为。ASGI 引入本身不代表性能提升，需以独立负载客户端及相同环境实测。
