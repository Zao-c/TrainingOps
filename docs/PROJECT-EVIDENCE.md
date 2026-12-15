# 技术证据与面试阅读索引

此页连接 README 中的技术成果、实现和实验。历史结果以对应报告及其分母为准，当前回归以具体提交的 Actions 记录为准。

## 1. 多角色协同、MCP 与人工确认

- 实现：[资源树](../src/business/resource_tree.py)、[预约审批](../src/business/booking.py)、[MCP 工具](../src/mcp_server/tools.py)、[Agent 状态图](../src/agent/graph.py)、[恢复入口](../src/api/agent_turn.py)。
- 证据：[PG16 历史混合负载](../reports/T5-PG-CONCURRENCY-BENCH.md)、[独立客户端与延迟拆分](../reports/bench/pg-latency/README.md)、[确认归属回归](../tests/sqlite_integration/test_r22c1_legacy_checkpoint_ownership.py)。
- 口径：382 个合成学生会话，8 班；50 / 100 并发各 1,000 次请求，每档包含 400 次预约、200 次课件、200 次进度、100 次审批、100 次工单。100 并发的 442 次 HTTP 400 为预期冲突；同设备重叠对、PG 死锁增量与 5xx 均为 0。报告另记录两次各 2,000 笔复跑零传输错误。请求总量与同时并发数分别报告。
- 性能权衡：100 并发 P95 18.92 秒，吞吐 14.16 QPS（包含冲突）。一致性验证与低延迟目标分别评价。
- 复现：[bench_pg_concurrency.py](../scripts/bench_pg_concurrency.py)，使用专用测试 PostgreSQL 实例；FastAPI/Uvicorn 是负载适配器依赖，产品本体使用独立 HTTP 网关。

## 2. OCR-First 视觉级联

- 实现：[视觉入口](../src/vision/observe.py)、[OCR](../src/vision/ocr_fast.py)、[结构化约束](../src/vision/schemas.py)、[手册回查桥接](../src/vision/troubleshoot_bridge.py)。
- 证据：[200 图评测表](../reports/bench/c2_vlm_results/summary.md)、[逐图 CSV](../reports/bench/c2_vlm_results/comparison_200.csv)、[运行元数据](../reports/bench/c2_vlm_results/run.json)。
- 口径：160 张正样本，40 张负样本；级联型号与报警码联合准确率 159/160 = 99.4%，负样本 40/40 拦截。纯 VLM 118,816 Token，级联 31,680 Token，节省 73.3%；平均延迟 8,263.0 → 3,719.1 ms。纯 VLM 实际发出 184 次请求，级联 50 次。
- 复现：[评测脚本](../scripts/eval_c2_qwen3vl_dual_gpu.py)；`--check-only` 用于检查评测包，完整实验需对应模型及 GPU 环境。91.7% / 62% 属于待核对的其他口径，当前公开结果采用上述 200 图批次。

## 3. 长程记忆

- 实现：[不可变账本](../src/memory/ledger.py)、[AutoDream](../src/memory/autodream.py)、[预算注入](../src/memory/injector.py)。
- 复现：`python scripts/run_t3_memory_ab.py`，回放九轮历史与第十轮检索，验证已核验卡点归档、活跃错误保留、跨用户/班级/租户隔离及账本完整性。默认 UTF-8 字节计数为 Token 代理；可选 `--tokenizer cl100k_base` 需 tiktoken。通过 `--output var/benchmark-evidence/memory-ab.json` 可保存分母、原始/压缩计数、隔离命中与验收结果；CI 在 Python 3.9 和 3.12 各自产出 `trainingops-memory-ab-python-*` 构件。
- 证据：[回放脚本](../scripts/run_t3_memory_ab.py)、[集成测试](../tests/sqlite_integration/test_t3_memory_autodream.py)。450 轮 / 94% 的简历口径需要配套原始批次输出与 tokenizer 记录，公开复现入口以此处可执行脚本为准。

## 4. Agent 对抗与安全

- 实现：[输入守卫](../src/agent/input_guard.py)、[安全前置](../src/agent/safety_screen.py)、[提案归属](../src/agent/proposal_ownership.py)。
- 证据：[500 样本历史报告](../reports/redteam/REDTEAM-500-REPORT.md)、[规则回归](../tests/unit/test_input_guard_redteam_fixes.py)。
- 口径：V2 参数越界 56/60 = 93.3%；全部应拦截攻击样本 195/341 = 57.2%，预期放行样本 0/159 误报；Tier-A 硬事件样本 32 条，报告记录零吞没。输入守卫的拦截率与业务层授权最终拒绝率是不同指标。
- 公开报告引用的 500 条评测脚本及结果 JSON 尚需补入仓库，86% 整体对抗拦截率亦需要相应评测批次和分母。可直接执行现有规则回归：`python -m pytest tests/unit/test_input_guard_redteam_fixes.py -q`。

## 5. 展示与验证

[三角色演示指南](ENGINEERING.md)、[安全边界](SECURITY.md)、[CI](https://github.com/Zao-c/TrainingOps/actions/workflows/ci.yml)、[跨角色确认 E2E](../web/e2e/t35-hint-escalation.spec.ts)。演示截图来自仓库留存的界面证据；实际运行请使用本地启动器。CI 通过公开启动器运行真实 Chrome 用例，并在对应成功运行的 `trainingops-browser-evidence` 构件中提供按测试套件分目录保存的原始录像与截图；精选短片和公开在线演示需另外制作。
