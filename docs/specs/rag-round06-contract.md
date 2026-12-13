# RAG-RETRIEVAL-ROUTING-06 接口契约（Lead 制定，A/B/C 共同遵守）

> 本轮目标：学生问正常教学问题，Agent 能真正去查；查到正确资料才引用；没可靠证据就明说，不编造。

## 1. 三处接口（互不越界）

```
用户提问
  │
  ├─[1] 意图路由  src/agent/nodes.py :: DeterministicRouter.classify(text) -> Intent
  │        输出：Intent 枚举值（ASK_STEP_KNOWLEDGE / REQUEST_DIFFICULTY / ASK_PROGRESS …）
  │        约束：纯函数、可解释、不读外部状态；写意图优先于知识意图
  │
  ├─[2] 知识检索  RealLibraryRAGService.search(query, task_version_id, top_k=…) -> dict
  │        输出：citations[]（每条形如 chunk_id=REAL-<doc_id>-<unit_index>）+ 观测字段
  │        约束：授权/SAFE 在 SQL 内下推；baseline 路径逐字节等价；新能力必须显式开启
  │
  └─[3] 引用核验  verify_citations(citation_ids) -> {all_resolved, per_id}
           输出：RESOLVED / NOT_FOUND_FABRICATED
           约束：只回读真实 SAFE 库行；伪造 id 一律 NOT_FOUND_FABRICATED
```

三处的职责边界：

| 层 | 允许改 | 禁止改 |
| --- | --- | --- |
| 意图路由 | classify 及其辅助常量/函数 | 图节点集合、条件边、AgentState、FailCode |
| 知识检索 | 查询表达式、候选合并、去重、top_k 参数 | 授权渲染、SAFE 过滤、provenance、FailCode |
| 引用核验 | 无（本轮不动） | 任何放宽 RESOLVED 判定的改动 |

## 2. 灰度与默认

| 开关 | 取值 | 默认 | 说明 |
| --- | --- | --- | --- |
| `rag_source` | library / synthetic / none | library | 数据来源（沿用） |
| `rag_query_mode` | baseline / improved / **multipath** | **baseline** | 查询处理与融合策略 |

- 全部为**服务端配置**（构造参数 > 环境变量），绝不读 HTTP 请求体；
- 未知值 `ContractError(FAIL_SCHEMA)` 失败关闭；
- 一键回退 = 改回 `baseline`；回退后同一查询的 chunk 序列必须与「从未启用候选」一致。

## 3. 本轮必答的四组指标（不得混用）

| 指标组 | 定义 | 数据来源 |
| --- | --- | --- |
| 路由正确率 | 知识问题进入检索节点的比例；写意图不被误路由的比例 | 真实 HTTP `/api/agent/turn` |
| 证据召回率 | Recall@k / MRR（k=3 与 k=5 **分别**报告） | 离线评测 + 真实 HTTP |
| 拒答质量 | 无答案/负例样本返回 0 引用的比例；虚构实体被拒比例 | 离线评测 |
| 端到端回答 | 有证据时引用可回查率；无证据时是否明说不编造 | 真实 HTTP |

**禁止**用「多召回」冒充「相关性提升」；**禁止**用平均分掩盖单条 1.0→0 的退化。

## 4. 硬约束（本轮红线）

1. **不重新引入** Round 17 清理的 23 条评测题面别名；实现里不得出现任何评测题面口语映射。
2. **不按冻结测试集答案硬编码**规则；实现中不得出现测验 id（Q10 等）、doc_id、chunk_id 或答案文本。
3. **不合并权限**：同 heading+body 的多份副本可以去重展示，但每条结果必须保留真实 doc_id / 页码 / 授权来源；不同课程的相似文档**绝不合并**授权。
4. 不改 AgentState(7) / FailCode(10) / 人工确认 interrupt / Checkpoint / 业务事务。
5. 不删测试、不弱化断言；不装新依赖、不下载模型、不新增付费服务。
6. PostgreSQL 无授权 DSN → NOT PERFORMED；不读凭据文件、不改 pg_hba.conf、不设假 DSN。

## 5. 验收门槛（全部满足才允许切换默认）

1. 正常知识问题能进入检索节点（真实 HTTP 证据）；
2. Recall@3 与 Recall@5 **均**不低于 baseline（k=3 是主链路真实值）；
3. 无关引用率不高于 baseline；
4. 无答案/负例拒答率不低于 baseline；
5. 无单条正例从 1.0 掉到 0；
6. 跨课程错误引用恒为 0；
7. 独立盲测集（C 新建）上方向一致（不得只在开发集上成立）。

任一条不满足 → **保持 baseline 默认**，在报告中写明原因，不强行切换。

---

## 6. 本轮实现结果（Lead 收口，真实数据）

### 6.1 模式接线

`rag_query_mode` 合法取值扩展为 **baseline / improved / multipath**，默认仍为 baseline：

| 取值 | 行为 |
| --- | --- |
| baseline | 原版 OR-of-bigrams 单路检索（**默认，逐字节未变**） |
| improved | 可解释查询处理（术语/ASCII/短语 + OR 收窄） |
| multipath | 两路召回 + RRF 融合 + 同页去重 + 有依据拒答 |

接线点：`src/rag/library_service.py` 的 `resolve_query_mode()` / `_query_fn_for_mode()` / `__init__`（`_multipath_default`）/ `search()`（`multipath` 未显式传入时跟随模式默认）。`src/api/app.py`、`src/agent/runner.py`、`src/rag/source.py` 透传，health 与 agent-turn 响应带 `rag_query_mode` 纯观测字段。

**一键回退**：`V2_RAG_QUERY_MODE=baseline` 或构造参数传 baseline；实测默认（未配置）与显式 baseline 的 chunk 序列逐字节一致。

### 6.2 盲测最终结果（冻结集，只跑一次，sha256=e26672f5…）

| 方案 | K | Recall@K | Precision@K | MRR | 误引用率 | 无答案拒答率 | 跨课程错误 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| baseline | 3 | 0.6400 | 0.2133 | 0.4600 | 0.8222 | 0.0000 | 0 |
| improved | 3 | 0.8000 | 0.2667 | 0.5867 | 0.7444 | 0.2000 | 0 |
| **multipath** | 3 | **0.8400** | **0.2800** | **0.6200** | **0.6667** | **0.6000** | 0 |
| baseline | 5 | 0.7600 | 0.1520 | 0.4860 | 0.8733 | 0.0000 | 0 |
| improved | 5 | 0.8000 | 0.1600 | 0.5867 | 0.8333 | 0.2000 | 0 |
| **multipath** | 5 | **0.8400** | **0.1680** | **0.6200** | **0.7600** | **0.6000** | 0 |

配对差值（vs baseline，bootstrap 95% CI）：

| 方案 | K | Recall Δ | CI | MRR Δ | CI | 误引用 Δ | CI | 退化样本 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| improved | 3 | +0.1333 | [0.000, 0.300] | +0.1056 | [0.017, 0.222] | −0.0778 | [−0.167, −0.011] | B15 |
| **multipath** | 3 | **+0.1667** | **[0.033, 0.300]** | +0.1333 | [0.039, 0.256] | **−0.1556** | **[−0.278, −0.056]** | **无** |
| multipath | 5 | +0.0667 | [0.000, 0.167] | +0.1117 | [0.024, 0.226] | −0.1133 | [−0.233, −0.013] | **无** |

### 6.3 门槛判定与决策

对照 §5 的 7 条门槛：

1. 知识问题进入检索节点 —— **满足**（真实 HTTP 5/5 进入 ASK_STEP_KNOWLEDGE）；
2. Recall@3 与 Recall@5 均不低于 baseline —— **满足**（0.84 vs 0.64 / 0.84 vs 0.76）；
3. 无关引用率不高于 baseline —— **满足**（0.667 vs 0.822 @K3；0.760 vs 0.873 @K5）；
4. 拒答率不低于 baseline —— **满足**（0.600 vs 0.000）；
5. 无单条正例 1.0→0 —— **满足**（multipath 两档 K 的 regressed_ids 均为空）；
6. 跨课程错误引用恒 0 —— **满足**（三方案全 0）；
7. 独立盲测集方向一致 —— **满足**（唯一一次盲测，与开发集方向一致）。

**决策（Lead）**：multipath **满足全部准入门槛**，但按本轮任务书「候选接入显式灰度路径、**不替换默认 baseline**」的要求，**保持 baseline 为默认**；multipath 作为**经盲测证明的推荐候选**，通过 `V2_RAG_QUERY_MODE=multipath` 或构造参数显式启用，随时可一键回退。

理由（如实记录）：

- 盲测集 n=30（25 正例 / 5 无答案），K=5 的 Recall CI 下界恰为 0，仍属边缘；
- 无答案仍有 2/5 未拒答（N01、N02）；
- 默认切换会改变全部既有 HTTP 行为，需单独一轮做全量回归与产品确认。
