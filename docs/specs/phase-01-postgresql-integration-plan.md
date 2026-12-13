# Phase 01 真实 PostgreSQL 集成测试方案（准备稿 · 未执行 · 未批准）

> **状态（诚实声明）**：本文是 2026-11-08 第五轮（m02481）的**只读方案准备稿**，
> 不是已执行的测试，不是已批准的 ADR，不是阶段验收通过。
> 本机**当前无法运行真实 PostgreSQL**：未安装服务端/客户端/Docker、5432 未监听、
> 无 Python PG 驱动、无 `langgraph-checkpoint-postgres`、无 DSN 环境变量。
> 本文所有测试项状态一律为 **NOT PERFORMED**。
> 涉及**系统安装、管理员权限或额外费用的前置条件，必须先取得用户明确同意**；
> 本轮一律未执行、未安装、未购买、未改写业务代码、未建库迁移。
> 现有 `133 passed`（第四轮）/ `145 passed`（第五轮）均为 SQLite + SqliteSaver +
> 合成数据 + 确定性/真实模型路由的 LOCAL SUBSTITUTE，**绝不冒充真实 PG 验收**。
> 护栏不变：仅 Mock / SQLite 通过 ≠ 真实 PostgreSQL 阶段验收通过。
>
> 历史口径：HALT-4 在第四轮已收窄为「真实 PostgreSQL、真实授权教学资料、
> 真实进程重启 Checkpoint 恢复仍未闭环」；本方案只针对其中的真实 PostgreSQL 部分。

---

## 0. 本文要解决的真实问题

用户 m02481 第一优先级：「准备 PostgreSQL 真实集成测试方案。涉及系统安装、
管理员权限或额外费用时先征求我同意。重点验证数据库事务、重复写入、权限和
进程重启恢复。」

当前 V2 的持久化证据全部来自 `src/persistence/db.py`（SQLite / StaticPool）与
`src/business/db.py`（独立 SQLite 业务库）、`src/agent/checkpointer.py` 的
`SqliteSaver.from_conn_string`。`tests/unit/test_agent_graph.py::test_T_A7`
（:157-191）确实是**两个真实 OS 进程**的 Checkpoint 恢复，但 checkpoint 落在
SQLite 文件里，不是 PostgreSQL。四轮/五轮反复出现的「真实 PG 未闭环」指的就是
这一层差异：事务隔离、UNIQUE 约束、跨连接可见性、进程间 checkpoint 持久化，
在 SQLite 与 PostgreSQL 上并不等价。

本方案给出：环境前置条件（逐项标 consent gate）、精确配置、gated 测试骨架设计、
四项重点测试的真实代码落点、以及「执行后如何取证」的清单。**本轮不落地骨架**，
因为落地 `tests/integration/` 需要新建文件/改 `pytest.ini`，属于用户授权范围外的
动作边界判断，留待用户批准后再做。

## 1. 本机真实环境核验（本轮只读，真实命令输出）

| 检查项 | 真实命令 | 结果 |
| --- | --- | --- |
| PG 客户端工具 | `where psql` / `where postgres` / `where pg_isready` / `where pg_config` | 全部 `INFO: Could not find files` (EXIT=1) |
| psql 版本 | `psql --version` | `command not found` (EXIT=127) |
| Docker | `docker --version` / `docker ps` | `command not found` (EXIT=127，二进制缺失，非仅 daemon 未启) |
| 5432 监听 | `netstat -ano` 精确 `:5432\s` / `Test-NetConnection 127.0.0.1 -Port 5432` | 只有 `0.0.0.0:54321`（误报，属 DownloadSDKServer.exe）；精确 5432 无输出；TcpTestSucceeded=False |
| PG 服务 | `Get-Service '*postgres*'` | count=0 |
| PG 环境变量 | `env | grep -i -E 'PG|POSTGRES|DATABASE|V2_|DB_'` | 无输出；`V2_PG_DSN` 未设置 |
| Python PG 驱动 | `.venv` 与系统 `D:/anaconda/python.exe` 的 `pip list` | `psycopg` / `psycopg2` / `psycopg2-binary` / `asyncpg` / `pg8000` 均未安装 |
| Checkpoint PG 后端 | 同上 | `langgraph-checkpoint-postgres` 未安装；仅 `langgraph==0.2.76` + `langgraph-checkpoint-sqlite==2.0.10` |
| 仓库配置 | `requirements.txt` / `pytest.ini` / 全仓 grep | 无 PG 驱动、无 alembic、无 `V2_PG_DSN`、无 `skipif` / `importorskip` / `os.getenv` gating；`pytest.ini` 4 行无 markers；`tests/` 仅 `unit/` 13 文件、无 `conftest.py`、无 `tests/integration/` |

结论：**真实 PostgreSQL 完全不可用，HALT-4 的 PG 部分仍未闭环。**

## 2. 前置条件（逐项 consent gate，本轮一律未执行）

| # | 类别 | 具体动作 | 为何须先征求同意 | 本轮状态 |
| --- | --- | --- | --- | --- |
| G1 | 系统安装 / 管理员权限 | 安装 PostgreSQL 服务端（Windows service），或安装 Docker Desktop 后拉 `postgres:16` 镜像 | 写系统目录、注册服务、需管理员 UAC；用户 m02481 明确要求先征求同意 | NOT PERFORMED |
| G2 | 可能额外费用 | 云 PostgreSQL（RDS / Supabase / Neon），或 Docker Desktop 商业许可 | 可能产生账单 / 许可费用；用户明确要求先征求同意 | NOT PERFORMED |
| G3 | pip 依赖安装 | `psycopg[binary]` 或 `psycopg2-binary` / `asyncpg` / `pg8000` + `langgraph-checkpoint-postgres` + `alembic` | 改动 `requirements.txt` / `.venv`；用户约束「不装依赖」默认边界 | NOT PERFORMED |
| G4 | 代码改动 | `src/persistence/db.py` / `src/business/db.py` 支持 PG DSN；`src/agent/checkpointer.py` 换 `PostgresSaver.from_conn_string`；`pytest.ini` 注册 `markers=integration` | 改正式业务实现与测试配置；本轮只准备方案 | NOT PERFORMED |
| G5 | 建库 / 迁移 | `CREATE DATABASE v2_pg_itest` / `v2_pg_biz`；`alembic upgrade head`；`PostgresSaver.setup()` | 对数据库实例有写副作用；须在 G1/G2 之后 | NOT PERFORMED |

**决策点（需用户回答）**：请选择 A（本地安装 PostgreSQL / Docker，走 G1+G3）
还是 B（云 PG，走 G2+G3），或 C（暂不推进，保留 NOT PERFORMED 证据）。
任一路径都需先确认 G3 的依赖写入与 G4 的代码改动范围。

## 3. 精确配置（口令不进仓库）

| 变量 | 示例值 | 用途 |
| --- | --- | --- |
| `V2_PG_DSN` | `postgresql+psycopg://v2itest:<pw>@127.0.0.1:5432/v2_pg_itest` | SQLAlchemy 业务主库 + checkpoint 库 |
| `V2_PG_BIZ_DSN` | `postgresql+psycopg://v2itest:<pw>@127.0.0.1:5432/v2_pg_biz` | 独立业务域库（对齐 `src/business/db.py` 的独立 Base） |
| `V2_PG_CKPT_DSN` | `postgresql://v2itest:<pw>@127.0.0.1:5432/v2_pg_itest` | `PostgresSaver.from_conn_string` 连接串 |
| `V2_PG_ITEST` | `1` | 显式开关；未设置则全部集成测试 skip |
| `V2_PG_THREAD_ID` | `itest-thread-<固定uuid>` | 两进程恢复共用的稳定 thread_id |

安全：口令只放在用户本地环境变量 / 未入库的 `.env`（`.gitignore` 已排除
`.env` / `.env.*` / `*.pem` / `*.key` / `*credential*`），库名带 `itest`，
fixture 用 `TRUNCATE` 隔离，测试文本 100% 合成，不上传真实学生数据。

## 4. Gated 集成测试骨架设计（本轮未落地，批准后再写）

放在 `tests/integration/`，每个模块头部固定：

```python
import os
import pytest

DSN = os.getenv("V2_PG_DSN")
GATE = (bool(DSN) and os.getenv("V2_PG_ITEST") == "1")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not GATE, reason="V2_PG_DSN/V2_PG_ITEST not set — real PG gated: NOT PERFORMED"),
]

psycopg = pytest.importorskip("psycopg")  # 驱动缺失即 skip，不 FAIL
```

- `pytest.ini` 须注册 `markers = integration: real PostgreSQL integration (gated)`
  （当前 4 行无 markers，属 G4）。
- 进程重启恢复项额外 `pytest.importorskip("langgraph.checkpoint.postgres")`。
- **禁止**用 `SqliteSaver` / `MemorySaver` / SQLite 连接串「充数」；
  未设置 gate 时测试必须 skip 并在报告里写 `NOT PERFORMED`，不得写「通过」。
- 每项用**另一条物理连接**回查（不是同一 session 的 identity map），
  否则无法证明真实提交/回滚。

## 5. 四项重点测试（状态一律 NOT PERFORMED）

### 5.1 事务 commit / rollback + 故障注入

真实代码落点：`src/business/service.py::run_transaction`（:109，before_commit
抛 `RuntimeError("injected DB fault before commit (F05)")` 回滚；after_commit
commit 后抛）、`src/persistence/repository.py::commit_difficulty`（:150/181/184/188）、
`src/assets/catalog.py`（:70/105/111）、`src/persistence/db.py::make_engine`（:11）、
`src/business/db.py::make_engine`（:21）。

- 正例：`fault=None` 提交后，另一连接查到 **1 条主表 + 1 条审计**。
- F05：`fault="before_commit"` 后，另一连接查到 **0 条主表 + 0 条审计**（回滚）。
- F06：`fault="after_commit"` 后，另一连接查到 **恰 1 条主表 + 1 条审计**，
  按 `operation_id` 查询返回已完成结果，不重复创建。
- 取证：两连接各自的 `SELECT count(*)` 原始输出、退出码、`trace_id`。

### 5.2 重复写入幂等 + UNIQUE 约束

真实代码落点：`src/persistence/models.py`（:62 operation_id UNIQUE）、
`src/business/models.py`（:28/59/82/121 AnomalyReportRow / AnomalyAuditRow）、
`src/persistence/repository.py::commit_difficulty`（:160-195）、
`src/agent/anomaly_nodes.py`（:119-124）、`src/tools/write.py::save_difficulty_record`（:32）、
`src/tools/proposal.py`（:3，operation_id 在 prepare 生成，resume 不重跑）。

- 两条**独立物理连接**并发提交同一 `operation_id`：触发真实
  `IntegrityError`（不是 SQLite 的模拟异常），服务捕获后按幂等返回
  `created=False`，最终主表 **恰 1 行**、审计表不要求 UNIQUE。
- 同时验证 F04（重复点击/重复 confirm）与 F06（响应丢失后按 op 查询）。
- 取证：两次 `count(*)`、异常类型与 `operation_id`、最终行数。

### 5.3 权限（跨用户 / 跨班级 / 身份字段注入）

真实代码落点：`src/contracts/identity.py`（`TrustedContext` 6 身份字段、
`assert_no_identity_fields`）、`src/persistence/repository.py`（:47/65/86/133/135）、
`src/business/service.py::require_class`（:59，`FAIL_AUTHZ class_id not in TrustedContext.class_scope_ids`）、
`src/api/extended.py`（:9/66/75 `_bctx`）。

- 三套 `TrustedContext`：学生甲 `C1-SYN` / 学生乙 `C2-SYN` / 教师仅 `C1-SYN`。
- 越权访问必须抛**显式 `ContractError(FAIL_AUTHZ, ...)`**，不是静默 404，
  Trace 不泄露正文、不含明文 `user_id`，含 `user_hash`。
- payload 里塞 `user_id` / `role` / `tenant_id` 等身份字段 → `parse_tool_input`
  抛 `FAIL_SCHEMA`，库内无明文身份列。
- 对应 V1.1 的 F02 / F10 与「教师不能把学生自报误当核验通过」。

### 5.4 进程重启恢复（真实 PostgreSQL Checkpoint）

真实代码落点：`src/agent/checkpointer.py::make_checkpointer`（:16 现为
`SqliteSaver.from_conn_string`）、`src/agent/runner.py`（:94/97/105/134/167，
`biz_db` / `ckpt_db` 当前是文件路径，须支持 DSN）。

- **两个真实 OS 进程**共用同一 `V2_PG_THREAD_ID`：
  进程 A `start` → `next=["human_confirm"]`、业务库 0 行、checkpoint 真实落在 PG；
  进程 B `resume CONFIRM` → 从 PG 读回 `write_kind` / `operation_id` / 待确认提案，
  不重跑 prepare（operation_id 稳定），`created=True` / `readback_found=True`、
  主表 1 行 + 审计 1 行。
- 对应 `tests/unit/test_agent_graph.py::test_T_A7`（:157-191）的 PG 版本，
  但 `SqliteSaver` 必须替换为 `PostgresSaver`，并调用 `PostgresSaver.setup()`。
- **明确禁止**把现有 SQLite 两进程恢复计入本项通过。

## 6. 执行后证据清单（将来做，不是现在）

- `reports/phase-01/test-evidence/pg-integration-*.stdout.txt`：真实命令、退出码、
  原始 stdout/stderr、Git commit、Python 与 PG 驱动版本、DSN 指纹（不含口令）、
  数据库种子版本、合成数据集版本。
- 每项测试的 `SELECT` 回查原始输出（另一物理连接）。
- 脱敏 Trace（含 `trace_id` / `operation_id` / `user_hash`，无明文身份）。
- 失败样本、跳过原因、以及 `NOT PERFORMED` 项仍 NOT PERFORMED 的如实标注。
- 测试通过门槛：四项的 commit/rollback、幂等、权限、进程重启恢复**全部有真实
  PG 执行证据且通过**；任何跨用户泄露 / 越权写入 / 重复业务写入 / 伪造教师核验
  均为阻断缺陷。

## 7. 本方案明确不做的事

- 不安装 PostgreSQL / Docker、不购买云服务、不写 `requirements.txt`。
- 不新建 `tests/integration/`、不改 `pytest.ini`、不改任何 `src/` 业务代码。
- 不建库、不跑迁移、不运行任何真实 PG 测试。
- 不把 SQLite / Mock / 确定性路由的结果改称为 PostgreSQL 结果。
- 不读取或上传未经授权的真实教学资料、学生信息与密钥。
- 不公开推送、不擅自使用付费接口。

---

**声明**：本文是「准备方案」，不是「已执行测试」，不是「已批准 ADR」，
不是「阶段验收通过」。真实 PostgreSQL 集成测试在用户批准 G1/G2 + G3 + G4
之前，状态保持 **NOT PERFORMED**。当前最新证据口径见
`docs/HANDOFF.md` 与 `reports/phase-01/test-evidence/EVIDENCE-MANIFEST.md`。
---

## 8. 第六轮补充（2026-11-08，m02839 第 4 条要求：PostgreSQL 优先免费本地方案）

> 本节是**只读可行性检查 + 待用户四选一决策**，不是安装记录、不是已连通结论。
> 本轮未安装任何软件、未 `pip install`、未建库、未连接任何数据库、未改口令。

### 8.1 本机可行性结论（真实命令输出，全部 EXIT 非 0 或否定）

| 检查项 | 真实结果 | 结论 |
| --- | --- | --- |
| `where psql` / `postgres` / `pg_isready` / `pg_config` | 全部 `INFO: Could not find files` EXIT=1 | 无 PG 工具链 |
| `psql --version` | EXIT=127 | 未安装 |
| `ls "C:/Program Files/PostgreSQL"` | No such file EXIT=2 | 未安装 |
| `where docker` / `where podman` | 未找到 EXIT=1 | 无容器运行时 |
| `ls "C:/ProgramData/DockerDesktop"` | EXIT=2 | 无 Docker Desktop |
| `wsl -l -v` | 「未安装用于 Linux 的 Windows 子系统」EXIT=1 | 无 WSL 发行版 |
| `wsl --status` | EXIT=50 | WSL 未启用 |
| `netstat` 精确 `:5432\s` | 无输出 EXIT=1（`0.0.0.0:54321` 是 `DownloadSDKServer.exe` 误报） | 5432 无监听 |
| `Get-Service *postgres*` | 空 | 无 PG 服务 |
| `.venv` 驱动探测 | psycopg / psycopg2 / asyncpg / pg8000 / `langgraph.checkpoint.postgres` 全 False | 无 PG 驱动与 PostgresSaver |
| `IsInRole(Administrator)` | `False`（连 `Get-WindowsOptionalFeature` 都返回 requires elevation EXIT=1） | **当前会话非管理员** |
| 环境变量 | 无 `PG*` / `DATABASE*` / `V2_PG_*` | 无 DSN |

**结论：本机当前没有任何可立即使用的 PostgreSQL 路径。** 三条候选方案都需要用户先做一次
超出「只读检查」范围的授权决定（见 8.2）。因此本轮**没有**执行安装，`HALT-4` 的真实
PostgreSQL 部分**保持未闭环**。

### 8.2 三个免费本地方案（供用户四选一；金额均为 0 元，均未执行）

| 方案 | 内容 | 需要用户同意的事项 | 代价 |
| --- | --- | --- | --- |
| **A. 原生安装** | EDB 免费安装包（PostgreSQL License）或官方 zip 二进制 | **系统安装/管理员权限**（安装包注册 Windows 服务并占用 5432） | 下载 ~300–350 MB，装后 500 MB–1 GB；重启后自启 |
| **A′. 原生免安装变体** | zip 二进制解压到用户目录，`initdb -D <用户目录>\pgdata`，`pg_ctl ... -o "-p 5433" start` | **无需管理员**，但需用户同意在本机落一个数据目录 | 手动启停、非自启、端口需记（建议 5433 避开 5432） |
| **B. WSL2** | 启用 `Microsoft-Windows-Subsystem-Linux` + `VirtualMachinePlatform`，装 Ubuntu + `apt install postgresql` | **管理员权限 + 重启** | Ubuntu 500 MB–1 GB + PG 300–400 MB；需常驻 1–2 GB 内存；跨 WSL↔Windows 文件访问会拖慢 pytest |
| **C. 继续 SQLite 并明确标注** | 不加 PostgreSQL | 无需授权 | 0 成本，但 SQLite 与 PG 在**事务隔离 / UNIQUE 并发 / 跨进程 checkpoint** 三件事不等价，`HALT-4` 真实 PG 部分保持未闭环 |
| **D. Docker Desktop** | 用官方 `postgres` 镜像 | **管理员权限 + 组织许可归属确认** | ~2–3 GB；需 WSL2/Hyper-V 后端；★Docker Desktop 对「≥250 员工或年营收 ≥1000 万美元」的组织不再免费，需 Pro/Team/Business 订阅。本项目通常属教育/小型，但**归属须由用户确认**；替代品 Podman/Rancher Desktop 免费，本机同样未装 |

**推荐顺序**：先 `A′`（免管理员、不影响系统、端口 5433 与任何现有服务互不干扰）；
若用户希望自启与省心，再考虑 `A`；`B`/`D` 代价最大，仅在用户已有 WSL/Docker 习惯时选。

> 无论选哪条，**都需要用户一句明确同意**；本轮不代替用户决定，也不预先安装。

### 8.3 本轮已落地的「无需安装即可完成」的前置改造（不连接任何数据库）

这些改动让 `postgresql://` 路径**至少不会因为低级错误炸掉**，且不改变 SQLite 下的任何行为：

| 文件 | 改动 | 为什么必须先做 |
| --- | --- | --- |
| `src/persistence/db.py` | 新增 `_sqlite_only_args(url)`，`make_engine` 只在 `sqlite` URL 上附带 `connect_args={"check_same_thread": False}` | `check_same_thread` 是 sqlite3 专有参数；换成 `postgresql+psycopg://` 后 psycopg 会在连接池深处抛 `TypeError`，报错**完全不指向这一行** |
| `src/business/db.py` | 同上（业务域独立引擎） | 同上 |
| `src/agent/checkpointer.py` | `make_checkpointer` 增 DSN 分支：`postgresql://` / `postgresql+` → `PostgresSaver.from_conn_string`；`ImportError` 时抛明确 `RuntimeError`（含依赖名与文档路径，并写明「Refusing to fall back to SQLite: that would fake F07 evidence」） | 防止「驱动缺失」被误当「PG 测试通过」；SQLite 路径逐字不变 |
| `pytest.ini` | 注册 `markers = integration: ... SKIPPED unless V2_PG_ITEST=1 and V2_PG_DSN are set` | 之后新增的 `tests/integration/` 才有合法 marker，且默认 skip 不会把未运行伪装成通过 |

**这四个改动不新增依赖、不改任何测试断言、不连接任何数据库。** 全套测试在改动后仍全部通过
（数量见 `docs/HANDOFF.md` §9.10）。

### 8.4 仍需用户批准后才能做的部分（本轮一律 NOT PERFORMED）

1. **G1 系统安装**：按 8.2 选定方案后安装 PG 服务端（`A`/`A′`/`B`/`D` 任一）。
2. **G2 Python 依赖**：`psycopg[binary]`（v3，**不是** psycopg2——`langgraph-checkpoint-postgres` 依赖 v3）
   与 `langgraph-checkpoint-postgres`（版本须与已装的 `langgraph-checkpoint==2.1.2` 对齐，需先做版本可行性验证），
   可选 `alembic`。这一步会写 `requirements.txt`，属于依赖变更，须同意。
3. **G3 建库**：`CREATE DATABASE v2_pg_itest` / `v2_pg_biz`，`PostgresSaver.setup()`（建 checkpoint 表）。
4. **G4 运行**：`V2_PG_ITEST=1` + `V2_PG_DSN` 等 5 个变量设置后运行 `tests/integration/`。
5. **G5 证据**：PG 版四项测试的真实 stdout/退出码/回查 SQL/Trace，写入 `reports/phase-01/test-evidence/`。

### 8.5 环境变量与口令纪律（不变）

- DSN 只放环境变量，**绝不写进仓库**；`.gitignore` 已排除 `.env` / `.env.*` / `*.pem` / `*.key` / `*credential*`。
- 证据里只记 DSN 指纹（`sha256[:8]`）与库名，不记口令明文。
- 库名一律带 `itest` 后缀，禁止指向任何真实库。
- fixture 用 `TRUNCATE` 隔离，测试结束不回滚用户数据（本来也没有真实数据）。

### 8.6 诚实声明（第六轮）

- 本节所述「本机无 PG」来自**本轮真实命令输出**，不是推测；但**没有**在安装后复验（因为没安装）。
- 全套测试仍跑在 **SQLite + SqliteSaver + 合成数据** 上，属 `LOCAL SUBSTITUTE`；
  **不得**把它写成 PostgreSQL 集成测试结果。
- `HALT-4` 的「真实 PostgreSQL / 真实进程重启恢复」部分**仍是开放阻断项**。
- 「仅 Mock/SQLite 通过 ≠ 阶段验收通过」这条护栏不因本节而放宽。
