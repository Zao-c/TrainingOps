# TrainingOps

[参与贡献](CONTRIBUTING.md) · [变更记录](CHANGELOG.md)

[![CI](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml)
![Python 3.9+ / 3.12](https://img.shields.io/badge/Python-3.9%2B%20%2F%203.12-3776AB?logo=python&logoColor=white)
![React + TypeScript](https://img.shields.io/badge/Frontend-React%20%2B%20TypeScript-61DAFB?logo=react&logoColor=black)
![PostgreSQL 16](https://img.shields.io/badge/Database-PostgreSQL%2016-4169E1?logo=postgresql&logoColor=white)

**TrainingOps 帮助工业机器人实训课的师生把课件、设备预约和成果审核串起来。** 学生可回查课件出处、写私人笔记、提交实训步骤。教师核对提交时的任务版本和步骤原文，管理员可从运营统计追溯到用机明细。

[本地离线演示](#快速启动) · [三角色演示与工程验证](docs/ENGINEERING.md) · [架构说明](docs/ARCHITECTURE.md) · [测试说明](tests/README.md)

本地演示使用 SQLite 和合成数据。对话中的业务操作可通过 LangGraph 暂停并等待人工确认，业务服务负责权限与资源冲突检查。PostgreSQL 并发测试与离线演示分开运行。

![TrainingOps 课堂智能助教与课件出处回查](reports/t4-evidence/student-assistant.png)

---

## 系统架构

```mermaid
flowchart LR
    U[学生 / 教师 / 管理员<br/>React + TypeScript] --> API[HTTP Gateway & RBAC<br/>/healthz · /readyz · 故障隔离]
    API --> G[LangGraph Agent Harness<br/>安全前置 · 断点确认 · TTL 检查点]
    API --> MCP[Thin MCP Server<br/>JSON-RPC 2.0 复用业务权限]
    G --> V[视觉排障级联<br/>OCR-First → Qwen3-VL-8B]
    G --> M[双层记忆<br/>PG16 不可变账本 + AutoDream]
    G --> DB[(PostgreSQL 16 / SQLite<br/>行级事务锁 · 幂等键)]
```

---

## 核心工程能力

- **多角色业务闭环与并发互斥**：支持课次发布版本冻结、任务领取与提交审核（教师只读核验锁定版本与实训步骤原文，结构级隔绝学生私人笔记）；设备预约采用“整室 → 工位 → 设备”资源树与半开区间判重，PostgreSQL 使用事务级锁协调竞争写入，实测范围见下表。
- **OCR-First 多模态视觉排障级联**：针对反光、倾斜、运动模糊、低照度四类工业现场翻拍扰动，采用亮度预处理 + 本地 OCR 优先，仅对低置信度样本降级调用远端视觉模型；Pydantic `extra="forbid"` 强制约束 4 字段结构化输出，排障建议强制回查设备手册。
- **双层记忆架构与隐私治理**：核心业务事实锁入 PostgreSQL 追加式不可变账本（数据库触发器阻断 `UPDATE`/`DELETE`/`TRUNCATE`）；非结构化多轮答疑由 AutoDream 按双时间窗离线压缩并剪枝已解决卡点；LangGraph Checkpointer 支持按线程 TTL 清理（自动跳过待人工确认的 `__interrupt__` 线程）。
- **标准化 MCP 协议与安全防线**：薄层 JSON-RPC 2.0 MCP Server 直接复用既有业务服务与权限校验（零重复 SQL）；安全前置拦截 Tier-A 高危设备事件（冒烟/漏电等）并直出应急处置卡；三通道（意图/课件/视觉）共用统一离线总闸与线程安全累计预算门禁。
- **性能与可观测性治理**：学生首页批量查询消除 N+1 瓶颈；追踪日志采用尾部倒序分块读取；运营汇总、管理授权与可选问数模块独立装配隔离故障，`/healthz` 与 `/readyz` 分层探活。

---

## 实测基准

以下为仓库留存的历史实验，结果仅适用于对应样本与配置。当前提交的回归结果请查看 GitHub Actions。

| 评估维度 | 对照基线 | 实测结果 | 详细证据 |
| --- | --- | --- | --- |
| **视觉排障级联（200 张光学扰动，Qwen3-VL-8B）** | 纯 OCR 83.1% / 纯 VLM 100%（8,263 ms，118,816 tok） | 级联 **99.4%（159/160）**，负样本 **40/40 零误放行**；VLM 调用 **↓72.8%**，Token **↓73.3%**，延迟 **↓55.0%** | [c2_vlm_results/summary.md](reports/bench/c2_vlm_results/summary.md) |
| **OWASP 对抗红队安全压测（500 条）** | 加固前存在高危事件被闲聊规则吞没漏洞 | 高危安全漏报 **0**，参数越界拦截 **V1 63.3% → V2 93.3%**，正常教学请求零误报 | [REDTEAM-500-REPORT.md](reports/redteam/REDTEAM-500-REPORT.md) |
| **PostgreSQL 混合负载** | 50 并发，1,000 请求，P95 8.86 秒，15.79 QPS | 100 并发，1,000 请求，P95 **18.92 秒**，14.16 QPS。8 笔预约成功，无重叠写入。442 笔预期冲突包含预约与审批 | [负载与审计结果](reports/T5-PG-CONCURRENCY-BENCH.md) |
| **自动化回归** | 本地单元、SQLite 与浏览器测试 | PostgreSQL 集成测试单独执行，详情见各次运行的日志与跳过项 | [CI 运行记录](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml) |

---

## 快速启动

### 1. 环境安装与本地离线演示（无需外部 API 密钥）

以下使用 Bash。CI 使用 Python 3.9 和 Node.js 24，前端要求 Node.js ≥ 22.12。首次安装依赖需要联网。

```bash
git clone https://github.com/Zao-c/TrainingOps.git
cd TrainingOps
python -m venv .venv
source .venv/bin/activate
export V2_ENV=development V2_AUTH_MODE=real
python -m pip install -r requirements.txt

# 构建前端并初始化合成数据
npm --prefix web ci && npm --prefix web run build
python scripts/seed_learning_demo.py --db var/demo/core.db

# 启动本地服务（默认确定性本地路由，零外部调用）
python scripts/run_demo.py --db var/demo/core.db --ckpt var/demo/ckpt.db --trace var/demo/trace.jsonl --port 8765 --rag-source none
```

启动后访问：`http://127.0.0.1:8765/app/learn`（学生端）、`/app/teach`（教师端）、`/app/manage`（管理端）。

> 合成演示账号：`admin_a` / `teacher_a` / `student_a` 等 5 个内置身份共用固定测试密码 `Test-Passw0rd!2026`，仅用于本地合成演示，且**仅限 `V2_ENV=development`**。
> 生产口径（`V2_ENV` 为 `production` / `prod` / `live`）会拒绝写入这批账号；确需在可弃演示部署中开启时须显式设置 `V2_ALLOW_TEST_IDENTITY_SEED=1`。

### 2. 启用在线模型（OpenAI 兼容接口 / DeepSeek / Google AI Studio）

在本地创建已 `.gitignore` 忽略的 `.credentials.local.json`（采用嵌套 `providers` 结构）：

```json
{
  "version": 1,
  "providers": {
    "deepseek": {
      "api_key": "<YOUR_API_KEY>",
      "base_url": "https://generativelanguage.googleapis.com/v1beta/openai"
    }
  }
}
```

```bash
python scripts/run_demo.py --db var/demo/core.db --ckpt var/demo/ckpt.db --trace var/demo/trace.jsonl \
  --port 8765 --credential-file .credentials.local.json --model gemini-3.5-flash-lite --real-course-answers
```

### 3. 容器化部署与自动化测试

```bash
python -m pytest tests/unit -m "not integration" -q
npm --prefix web run typecheck
```

容器部署请先参照 [.env.example](.env.example) 在部署主机私下配置环境变量，替换占位密码。用 `docker compose config -q` 检查配置后再执行 `docker compose up --build`。默认启动不创建演示账号。

---

## 项目结构

```text
TrainingOps/
├── src/
│   ├── agent/          # LangGraph 编排、模型路由与预算门禁、Checkpointer TTL、安全前置护栏
│   ├── api/            # HTTP 服务网关、三角色路由、/healthz & /readyz 探针与故障隔离
│   ├── memory/         # PostgreSQL 不可变审计账本与 AutoDream 双时间窗画像压缩
│   ├── mcp_server/     # 薄层 JSON-RPC 2.0 MCP Server（复用既有权限与服务）
│   ├── persistence/    # SQLAlchemy 模型、Alembic 迁移与双库目标解析
│   ├── tasks/          # 课次版本冻结、任务领取、教师只读提交详情与待办分页
│   ├── teaching/       # 学生首页批量查询、竞赛规则巡检与教学运营服务
│   └── vision/         # 亮度预处理 + OCR-First + VLM 视觉排障级联
├── web/                # React + TypeScript + Ant Design 三角色工作台与 Playwright E2E
├── migrations/         # Core / Business 分界 Alembic 数据库迁移脚本
├── scripts/            # 合成数据初始化、迁移、在线热备与评测脚本
├── tests/              # 单元测试、PostgreSQL 集成测试与 HTTP 契约金标
└── reports/            # 视觉级联、记忆压测、红队安全与审计整改实测报告
```

---

## 数据合规与使用边界

- 本仓库**不包含任何真实学生信息、未授权校内教材或外部 API 密钥**；内置资产清单与演示数据均为脱敏合成样例。
- 默认配置下关闭所有外部模型出站调用，仅在显式提供本地凭据与启动参数时启用远端推理。
- 面向单机/教学演示默认提供角色切换与模拟设备状态；生产级多租户接入需在网关层替换可信身份源（OIDC/JWT）。
