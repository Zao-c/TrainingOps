# scripts/ — 运维与演示入口

本目录只保留**仍被运行期、测试或文档引用**的入口脚本。一次性的历史排查脚本
（`review_round*` / `*probe*` / `*diag*` 中零引用的部分）已移出仓库，避免公开
仓库变成开发过程日志的堆积场。

约定：所有脚本都可以从仓库根目录以 `python scripts/<name>.py ...` 运行；
依赖 `.venv` 中的既有依赖，不引入新第三方包。

## 核心稳定入口

| 脚本 | 用途 | 典型调用 |
| --- | --- | --- |
| `run_demo.py` | 启动本地 HTTP 演示服务（三角色页面 + JSON 接口） | `python scripts/run_demo.py --db var/demo/core.db --ckpt var/demo/ckpt.db --trace var/demo/trace.jsonl --port 8765` |
| `seed_learning_demo.py` | 生成合成教学演示数据（课次、任务、课件、领取记录） | `python scripts/seed_learning_demo.py --db var/demo/core.db` |
| `migrate.py` | 执行数据库迁移（Alembic 封装） | `python scripts/migrate.py` |
| `courseware_demo.py` | 合成课件内容的数据源模块（被种子脚本导入，不单独运行） | — |

## 部署与运维

| 脚本 | 用途 |
| --- | --- |
| `d05_deploy_preflight.py` | 部署前检查（配置、目录、资产库与授权登记是否就位） |
| `d05_deploy_migrate.py` | 部署阶段的迁移执行 |
| `d05_deploy_init.py` | 首次初始化（建库、建表、必要种子） |
| `d05_deploy_log.py` | 采集运行日志用于排障 |
| `d05_compose_verify.py` | 校验容器编排后的服务可用性 |
| `d05_pg_backup_restore.py` | PostgreSQL 备份与恢复演练 |

## 演示与评测

| 脚本 | 用途 |
| --- | --- |
| `demo_phase02_multimodal.py` | 多模态（图片 + 文本）演示 |
| `demo_round10_pg_flow.py` | PostgreSQL 业务流程演示 |
| `run_t2_vision_ab.py` / `run_t3_memory_ab.py` | 视觉级联与双层记忆的 A/B 评测 |
| `eval_real_model.py` 等 `eval_*` | 模型与检索质量评测；产出写入 `reports/` |
| `bench_pg_concurrency.py` | PostgreSQL 并发预约基准 |

## 维护规则

1. **新增脚本前先问"谁调用它"**。只服务于一次排查的脚本，结论写进
   `reports/` 即可，不必留在 `scripts/`。
2. **移动或删除脚本前先做引用扫描**，范围至少覆盖 `src/`、`tests/`、
   `docs/`、`.github/`、`README.md`、`Dockerfile`、`docker-compose.yml`。
3. **脚本不得成为第二套实现**。业务逻辑留在 `src/`，脚本只负责装配、参数
   解析与输出。
4. 涉及真实教学资产或外发模型的脚本，必须遵守 `docs/SECURITY.md` 的边界。
