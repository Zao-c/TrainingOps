<div align="center">

<img src="docs/media/mark.svg" width="64" alt="">

# TrainingOps

**面向工业实训的多角色智能协同平台**<br>
Agent-powered Industrial Training Operations

[![V2-D05 CI](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-326994?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-105c58)
![React](https://img.shields.io/badge/React-TypeScript-214560?logo=react)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169a1?logo=postgresql&logoColor=white)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-007365)](LICENSE)

[快速启动](#快速启动) · [系统架构](#系统架构) · [性能与评测](#性能与评测) · [工程文档](docs/ENGINEERING.md)

</div>

![学生从课程助教的回答回到课件原页，补充尝试记录并确认提交，教师核验同一条实训困难](docs/media/walkthrough.webp)

**抓取和放置的点位，先记哪一个？** 学生可以沿助教的引用回到课件原页。若仍有困难，学生确认后，教师能看到当前步骤、已预约工位、助教提示和学生试过的方法。核验后，记录仍保留“学生自报”标记。

[完整演示 MP4 · 1 分 42 秒](https://github.com/Zao-c/TrainingOps/raw/refs/heads/main/docs/media/demo.mp4) · [静态截图与分镜](docs/product-tour.md) · [本地复现](#快速启动)

## 产品功能

| 课程助教 | Agent 写入确认 |
| --- | --- |
| [![课程助教给出步骤提示和第 2 页引用](docs/media/assistant.webp)](docs/media/assistant.webp) | [![学生在提交前核对实训困难](docs/media/confirm.webp)](docs/media/confirm.webp) |
| 按当前章节提问，点击引用查看课件原文。 | 学生核对上报内容，确认前可以取消。 |
| **教学协同** | **设备运营** |
| [![教师查看已批准的预约和待核验的自报记录](docs/media/teacher.webp)](docs/media/teacher.webp) | [![管理员查看设备用机与预约统计](docs/media/admin.webp)](docs/media/admin.webp) |
| 教师审批设备预约、核验困难记录，也可独立审核任务成果。 | 管理员按班级查询预约和使用次数，从汇总结果进入明细。 |

## 快速启动

准备 Python 3.12 和 Node.js 22.12+。安装依赖需要联网，运行演示无需模型密钥或 PostgreSQL。

```bash
git clone https://github.com/Zao-c/TrainingOps.git
cd TrainingOps
python -m venv .venv
source .venv/bin/activate
# Windows PowerShell 请改用 .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
npm --prefix web ci
npm --prefix web run build
python scripts/showcase.py
```

用独立浏览器配置文件分别登录 [学生端](http://127.0.0.1:8765/app/learn) `student_a`、[教师端](http://127.0.0.1:8765/app/teach) `teacher_a` 和 [管理端](http://127.0.0.1:8765/app/manage) `admin_a`。合成账号共用本地演示密码 `Test-Passw0rd!2026`。

首先进入 **工业机器人操作与编程 → 进入课件课堂 → 示教器操作与轨迹编程**，点击“问课程助教”，输入“请解释记录关键点与动作”。

启动器仅监听本机回环地址。按 Ctrl+C 停止后会清理临时 SQLite 数据。要体验视频末尾的运营统计，请重新运行 `python scripts/showcase.py --with-operations`。

## 系统架构

![React 工作台经 HTTP 网关进入 LangGraph 或业务服务，MCP 复用业务服务，底层采用 PostgreSQL 或本地 SQLite](docs/media/architecture.svg)

| 工程问题 | 关键约束与源码 |
| --- | --- |
| 模型能看到哪些课件？ | [检索授权](src/library/authz.py)和[外发许可](src/agent/courseware_answer.py)分开判断。若所有片段都被过滤，拒绝外发且不预扣 Token。 |
| 同一台设备被同时预约怎么办？ | [资源树](src/business/resource_tree.py)覆盖整室、工位和设备。[预约服务](src/business/booking.py)在事务内检查半开时间区间冲突。 |
| 屏幕照片无法识别怎么办？ | [视觉入口](src/vision/observe.py)先判断图片质量，再走 OCR 和按需 VLM。质量不合格时提示重拍。 |
| 如何区分历史困难与当前问题？ | [事件账本](src/memory/ledger.py)保留事实，[AutoDream](src/memory/autodream.py)按双时间窗整理画像，[注入器](src/memory/injector.py)按预算选择上下文。 |

[架构详解](docs/ARCHITECTURE.md) · [MCP 工具](src/mcp_server/tools.py) · [模型出站策略](src/agent/model_router.py)

## Agent 工作流

![问答经过检索和引用核验，写入经过提案、人工确认、事务提交与独立读回](docs/media/agent.svg)

[LangGraph 状态图](src/agent/graph.py)在等待人工确认时保存断点。恢复时，[API](src/api/agent_turn.py)检查提案归属和操作编号，[写入工具](src/tools/write.py)再次核对提案版本。取消或要求修改都会结束本次写入。

**确认后断网会怎样？** 如果服务端已经提交，但浏览器没有收到响应，界面允许重试原操作。若写入已提交而独立读回失败，界面单独提示“核验待完成”。[浏览器回归用例](web/e2e/t35-hint-escalation.spec.ts)覆盖这两种情况。教师对学生上报的核验另行记录。

## 性能与评测

### OCR 优先的视觉级联

![相对 VLM Only，级联方案的模型 Token 总量下降 73.3%，平均延迟下降 55.0%，VLM 请求次数下降 72.8%](docs/media/cascade.svg)

| 方案 | 型号和报警码均正确 | VLM 请求 | 总 Token | 平均耗时 |
| --- | ---: | ---: | ---: | ---: |
| OCR Only | 133/160 | 0 | 0 | 1,544 ms |
| VLM Only | 160/160 | 184 | 118,816 | 8,263 ms |
| Cascade | 159/160 | 50 | 31,680 | 3,719 ms |

三种方案均拦截了 40 张负样本。与 VLM Only 相比，级联方案正确识别的正样本少了 1 张，VLM 请求减少了 134 次。调用量和耗时按全部 200 张图统计。[原始汇总](reports/bench/c2_vlm_results/summary.md)

### 记忆、并发与安全

| 实验 | 观测结果 | 复现与限制 |
| --- | --- | --- |
| AutoDream 记忆回放 | 注入内容从 3,167 降至 97 字节，旧卡点误触发从 3/3 降至 0/3，活跃错误仍召回 2/2。 | [离线回放](scripts/run_t3_memory_ab.py)按 UTF-8 字节计量，使用确定性探针，未调用模型。 |
| PostgreSQL 16 混合负载 | 100 并发、1,000 请求，8 个槽位各有 1 个胜出者，0 重叠写入，0 个 5xx。442 次预期冲突，P95 为 18.92 秒。 | [本机压测](reports/T5-PG-CONCURRENCY-BENCH.md)验证一致性。[延迟拆分](reports/bench/pg-latency/)另列多轮数据。 |
| Agent 输入防护 | V2 规则拦截 195/341 条攻击样本（57.2%），159 条预期放行样本中误报为 0。 | [红队报告](reports/redteam/REDTEAM-500-REPORT.md)记录未拦截的样本和规则边界。 |

## 项目结构

```text
src/
  api/  auth/  authz/              HTTP、身份与权限
  agent/  mcp_server/  tools/      状态图、协议与工具
  teaching/  tasks/  business/     教学、任务与设备
  rag/  library/  vision/  memory/ 检索、视觉与记忆
web/                              React 工作台与浏览器测试
scripts/  tests/                  启动、回放与回归测试
docs/  reports/                    工程文档与实验记录
```

## 开发与测试

[持续集成](.github/workflows/ci.yml)覆盖 Python 3.9 和 3.12、SQLite、PostgreSQL 16、三角色 Chrome 测试及 Docker 镜像构建。浏览器截图和录像随 CI 运行保存在 `trainingops-browser-evidence` 构件中。

```bash
python -m pytest tests/unit -m "not integration" --basetemp=.pytest_tmp -q
python -m pytest tests/sqlite_integration -m "not integration" -n auto --dist loadscope --basetemp=.pytest_tmp -q
python scripts/run_t3_memory_ab.py
npm --prefix web run typecheck
```

[测试说明](tests/README.md) · [工程指南](docs/ENGINEERING.md) · [贡献指南](CONTRIBUTING.md) · [变更记录](CHANGELOG.md)

**运行边界**　演示使用合成身份、合成资料和离线路由。真实模型需要单独配置，真实教学资料需要独立授权。部署前请阅读[安全边界](docs/SECURITY.md)并运行[部署预检](scripts/d05_deploy_preflight.py)。

## License

TrainingOps is licensed under the [Apache License 2.0](LICENSE).
