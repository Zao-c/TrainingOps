# Python 运行环境迁移

## 目标与兼容边界

Python 3.12 是本次 PR 提议的默认运行环境：正式容器、静态检查、真实 PostgreSQL 16 集成测试、浏览器 E2E 均使用 3.12。Python 3.9 保留在单元与 SQLite 集成测试矩阵中，作为既有开发环境的过渡兼容证据；其官方安全支持周期已于 2025 年结束。生产环境应使用 3.12 镜像。依赖版本、数据库迁移链、Agent 契约和业务代码保持原样，以隔离解释器迁移的影响。

## 开发环境

建议使用 Python 3.12 新建虚拟环境（先将现有旧环境移到仓库外）：

```bash
python3.12 -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows: py -3.12 -m venv .venv
# Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m pip check
python -m compileall -q src scripts tests
python -m pytest tests/unit -m "not integration" -q
python -m pytest tests/sqlite_integration -m "not integration" -n auto --dist loadscope -q
```

在仓库的 `var/` 下建立临时库，沿用既有演示及测试文档。避免将现有生产库用作兼容性测试目标。Windows 用户可先在 PowerShell 选择上述 Windows 命令。

## 合并门禁

- Python 3.9 / 3.12 单元与 SQLite 回归分别通过，矩阵不因另一版本失败而取消。
- Python 3.12 真实 PostgreSQL 测试通过，保留既有 JUnit 零跳过门禁。
- Python 3.12 + Node 24 的三角色 Chrome E2E 通过。
- Docker 镜像必须实际构建成功，并验证镜像内 Python 3.12、非 root 用户、关键依赖导入和 pip check。
- 依赖冲突通过最小、独立的修复处理，不通过跳过测试消除差异。

## 发布与回退

CI 通过后再合并并发布；部署前在隔离环境验证镜像启动、/readyz、迁移及备份恢复。保留上一已知可用镜像的标识，按运维流程回退。由于本次没有更改数据库模式或依赖固定版本，解释器迁移本身不要求新增数据库迁移。

下一阶段：Python 3.13 兼容性评估、生产依赖与开发/评测依赖分组、可复现传递依赖锁及 ASGI 入口迁移。当前 CI 证据仅覆盖配置中明确执行的场景；生产部署和外部模型验收单独验证。
