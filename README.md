# TrainingOps · 多角色企业协同 Agent 平台

[![CI](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.9%20%7C%203.12-3776AB?logo=python&logoColor=white)
![React](https://img.shields.io/badge/React-TypeScript-61DAFB?logo=react&logoColor=black)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)

面向工业机器人实训的全栈 AI Agent 项目：学生查课件、记录困难、提交任务；教师发布任务、核验成果；管理员管理设备预约与运营数据。Agent 通过人工确认连接业务流程，权限、冲突检查和持久化由确定性服务负责。

**LangGraph · MCP · PostgreSQL · React / TypeScript · OCR / Qwen3-VL**

[快速启动](#快速启动) · [产品演示](#产品演示) · [系统架构](#系统架构) · [实验与源码索引](docs/PROJECT-EVIDENCE.md) · [CI](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml)

![学生端：课程助教、课件引用和课堂上下文](reports/t4-evidence/student-assistant.png)

## 产品演示

| 学生：课件学习与任务记录 | 教师：教学工作台与成果审核 |
| --- | --- |
| ![学生课堂](reports/t4-evidence/student-classroom.png) | ![教师工作台](reports/t4-evidence/teacher-workbench.png) |
| **管理员：设备运营与异常看板** | **教师：待审核记录** |
| ![运营看板](reports/t4-evidence/manage-andon.png) | ![教师审核队列](reports/t4-evidence/teacher-review-queue.png) |

推荐体验路径：学生查看课件引用 → 提交困难 → 人工确认 → 教师查看记录与核验 → 管理员查看运营数据。高危事件另有[安全提示界面](reports/t4-evidence/student-stop.png)。操作细节及自动化用例见[三角色演示指南](docs/ENGINEERING.md)。

## 核心技术与可核查成果

| 技术问题 | 实现与历史实验 |
| --- | --- |
| 多角色并发协同 | 资源树、半开区间判重、PostgreSQL 事务锁；382 个合成学生会话，100 并发 / 1,000 次混合请求，8/8 槽位唯一胜出、重叠写入及 5xx 均为 0；P95 18.92 秒。[压测报告](reports/T5-PG-CONCURRENCY-BENCH.md) |
| 视觉级联推理 | OCR 优先、低置信度调用 VLM；200 张评测图像中 160 张正样本的型号与报警码联合准确率 99.4%（159/160），相较纯 VLM 总 Token 减少 73.3%。[结果](reports/bench/c2_vlm_results/summary.md) |
| 长程记忆 | 不可变事件账本、双时间窗画像及预算注入；提供跨会话回放、旧卡点归档与隔离验证。[复现实验](scripts/run_t3_memory_ab.py) |
| Agent 安全 | LangGraph 断点确认、MCP 权限复用、输入守卫及 Tier-A 安全提示；500 条固定样本的 V2 规则评测中参数越界拦截率 93.3%、攻击样本总体拦截率 57.2%、预期放行样本误报 0。[报告](reports/redteam/REDTEAM-500-REPORT.md) |

以上数据属于具体历史实验配置，当前代码回归结果见 Actions；详细分母、复现条件与实验边界见[证据索引](docs/PROJECT-EVIDENCE.md)。

## 快速启动

本地展示采用 SQLite、合成数据和确定性路由，使用真实应用接口与三角色界面。安装依赖及前端构建需要联网，运行演示无需外部模型密钥。

环境：Python 3.12（CI 亦覆盖 3.9）、Node.js 22.12+。

```bash
git clone https://github.com/Zao-c/TrainingOps.git
cd TrainingOps
python -m venv .venv
source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
npm --prefix web ci
npm --prefix web run build

python scripts/showcase.py
```

打开 [学生端](http://127.0.0.1:8765/app/learn)、[教师端](http://127.0.0.1:8765/app/teach)、[管理端](http://127.0.0.1:8765/app/manage)。合成账号为 `student_a`、`teacher_a`、`admin_a`，本地测试密码均为 `Test-Passw0rd!2026`。多角色请使用独立浏览器配置文件。

启动器每次创建独立临时 SQLite 数据库，清除继承的项目部署配置，限定回环地址与离线模式，仅启用合成资料授权。服务就绪后打印访问地址。Ctrl+C 停止并清理临时数据。需要运营样例时使用 `python scripts/showcase.py --with-operations`；需要其他端口时使用 `--port 8766`。

CI 使用相同入口执行三角色 Chrome 用例（`--verify`），并将截图和原始浏览器录像保存在 Actions 的 `trainingops-browser-evidence` 构件中。

<details>
<summary>在线模型、容器与开发测试</summary>

在线模型需要显式传入本地凭据文件；参考 [工程指南](docs/ENGINEERING.md) 和 [安全边界](docs/SECURITY.md)。产品服务由 Python HTTP 网关承载，FastAPI/Uvicorn 用于独立 PostgreSQL 压测适配层。

```bash
python -m pytest tests/unit -m "not integration" -q
npm --prefix web run typecheck
```

容器部署参照 [.env.example](.env.example) 配置真实环境变量，执行 `python scripts/d05_deploy_preflight.py`（先将配置导入当前进程环境），再检查 `docker compose config -q`。生产身份、真实资产授权和运维验收另行处理。

</details>

## 系统架构

```mermaid
flowchart LR
    U[学生 / 教师 / 管理员] --> WEB[React + TypeScript]
    WEB --> API[HTTP Gateway / RBAC]
    API --> G[LangGraph Agent]
    API --> S[确定性业务服务]
    MCP[MCP Server] --> S
    G --> R[RAG / 视觉级联]
    G --> H[人工确认 / Checkpoint]
    H --> S
    G --> M[记忆账本 / AutoDream]
    S --> DB[(PostgreSQL / SQLite)]
    M --> DB
```

## 核心源码

| 模块 | 阅读入口 |
| --- | --- |
| Agent 状态图、确认与恢复 | [graph.py](src/agent/graph.py) · [confirmation.py](src/agent/confirmation.py) · [agent_turn.py](src/api/agent_turn.py) |
| 资源竞争与事务 | [resource_tree.py](src/business/resource_tree.py) · [booking.py](src/business/booking.py) |
| MCP | [server.py](src/mcp_server/server.py) · [tools.py](src/mcp_server/tools.py) |
| OCR / VLM | [observe.py](src/vision/observe.py) · [ocr_fast.py](src/vision/ocr_fast.py) |
| 记忆管理 | [ledger.py](src/memory/ledger.py) · [autodream.py](src/memory/autodream.py) · [injector.py](src/memory/injector.py) |
| 权限与安全 | [proposal_ownership.py](src/agent/proposal_ownership.py) · [input_guard.py](src/agent/input_guard.py) · [safety_screen.py](src/agent/safety_screen.py) |
| 前端与端到端测试 | [ChapterChat.tsx](web/src/features/assistant/ChapterChat.tsx) · [Playwright](web/e2e/) |

[架构详情](docs/ARCHITECTURE.md) · [测试说明](tests/README.md) · [贡献指南](CONTRIBUTING.md) · [变更记录](CHANGELOG.md)

## 项目边界

展示环境使用合成身份与模拟设备状态，离线答案来自本地规则与课件抽取；真实模型质量、外部资产授权及 PostgreSQL 并发能力分别由对应实验验证。公开仓库适用于技术展示与评测复现，企业客户环境需要单独验收。
