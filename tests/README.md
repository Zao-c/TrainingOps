# 测试指南

从仓库根目录执行，依赖安装见[贡献指南](../CONTRIBUTING.md)。涉及外部服务、付费模型或专有素材的场景单独记录，不能由离线测试结果推断。

## 本地快速回归

```bash
python -m pytest tests/unit -m "not integration" -q -rs
python -m pytest tests/sqlite_integration -m "not integration" -n auto --dist loadscope -q -rs
```

单元测试覆盖路由、契约和纯逻辑。SQLite 套件执行 HTTP 与文件数据库场景，资源有限时可把 `-n auto` 改成 `-n 2`。用 `-rs` 检查跳过原因。[conftest.py](conftest.py) 为 pytest 进程设置演示认证，浏览器测试则启动独立服务验证真实登录流程。

## PostgreSQL 16

使用 [CI 配置](../.github/workflows/ci.yml) 的 `postgres_integration` 作业作为可执行参考。仅连接可丢弃的隔离实例，测试可能创建和删除数据库。

1. 按作业的 services 和 env 段准备测试实例、核心库、业务库、检查点库与迁移测试库。为各连接配置对应 DSN 与模板名。
2. 同时启用 `V2_PG_ITEST=1` 和 `V2_D05_PG=1`，完成辅助库创建和 Alembic 迁移。只设置前者会跳过部分测试。
3. 运行该作业列出的测试文件并生成 JUnit XML。核对测试数大于零，失败、错误和跳过均为零。没有 PostgreSQL 时请注明未验证。

## 浏览器回归

安装前端依赖后运行 `npm --prefix web run build`。Playwright 使用本机 Google Chrome 的 `chrome` 通道。服务与测试使用两个终端，以下为单独运行课堂套件的 Bash 示例。

终端 A 在已激活的 Python 虚拟环境中运行。每轮使用独立目录以保留初始学习状态。

```bash
export V2_ENV=development V2_AUTH_MODE=real
mkdir -p var
run_dir=$(mktemp -d var/browser-XXXXXXXX)
python scripts/seed_learning_demo.py --db "$run_dir/core.db"
python scripts/run_demo.py --db "$run_dir/core.db" --ckpt "$run_dir/ckpt.db" --trace "$run_dir/trace.jsonl" --rag-source none
```

终端 B 等待服务就绪后执行以下命令。

```bash
export TRAININGOPS_BASE_URL=http://127.0.0.1:8765
curl --fail --silent "$TRAININGOPS_BASE_URL/api/health"
npm --prefix web run test:e2e -- classroom.spec.ts
```

结束后在终端 A 使用 Ctrl+C 停服。完整回归按 CI 的 `run_suite` 顺序从新库开始，先跑 learner-home，再跑课堂、助教、实训、教师和提示升级。运营套件需要另起新库，在播种命令后追加 `--with-operations` 并单独运行 `operations-and-access.spec.ts`。本机代理影响回环请求时设置 `NO_PROXY=127.0.0.1,localhost`。
