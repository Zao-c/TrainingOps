# RAG 检索灰度发布契约（RAG-QUALITY-GATE-05）

> 状态：由 Lead 制定，A/B/C 共同遵守。**默认 baseline**，候选模式必须显式开启且可一键回退。

## 1. 两个正交的开关（不要混淆）

| 开关 | 取值 | 作用 | 默认 | 来源 |
| --- | --- | --- | --- | --- |
| `rag_source` | `library` / `synthetic` / `none` | **数据来源**：真实库 / 合成语料 / 关掉 RAG | `library` | 构造参数 > `V2_RAG_SOURCE` |
| `rag_query_mode` | `baseline` / `improved` | **查询处理**：OR-of-bigrams / 可解释候选 | `baseline` | 构造参数 > `V2_RAG_QUERY_MODE` |

两者都是**服务端配置**，绝不来自 HTTP 请求体、query、header。未知取值一律 `ContractError(FAIL_SCHEMA)` 失败关闭，不猜测、不静默回退。

```
Agent 主图 build_graph(rag_service=...)
      │
      ├── rag_source=library ──> RealLibraryRAGService(material_scope, query_mode=?)
      │                                   ├── query_mode=baseline -> src.library.search._fts_query
      │                                   └── query_mode=improved -> src.rag.retrieval.build_fts_query
      ├── rag_source=synthetic -> CourseRAGService（旧 CH-SYN-*）
      └── rag_source=none      -> None（EV-SYN-* 业务资料桩）
```

## 2. 候选模式准入门槛（硬门槛，缺一不可）

只有下列全部成立，才允许「显式配置启用 improved」：

1. **相关性不退化**：在冻结测试集上 Recall@5、Precision@5、MRR 均不低于 baseline；
2. **无关引用下降**：无关引用率 micro 严格低于 baseline；
3. **拒答不退化**：无答案/负例拒答率不低于 baseline，误引用率不上升；
4. **授权零回归**：跨课程错误引用 `cross_course_error_citations` 两模式均恒为 0；
5. **无单项明显退化**：不存在某条正例 Recall 从 1.0 掉到 0 的情况（Q10 类）——若存在，必须修复或降级为已知局限并保持 baseline 默认；
6. **真实 HTTP 主链路通过**：Agent 主图真实启用 improved 后，引用可回查、无答案正确拒答、跨班不越权。

任一条不满足 → **保持 baseline 默认**，在报告里写明原因，不强行上线。

## 2.1 主链路真实边界（Lead 实测，必须写进任何"已上线"声明）

外部 Agent 请求要经过两层，**检索质量只是其中一层**：

```
用户问句 --[1] DeterministicRouter.classify()--> intent
          --[2] 仅当 intent=ASK_STEP_KNOWLEDGE 才进 ask_step_knowledge 节点
                --[3] rag_service.search(query, tv, top_k=3)  <-- 检索层
```

实测（真实 HTTP + 真实库）：

| 查询 | intent | 是否进检索 | top_k=3 命中 Q10 证据 |
| --- | --- | --- | --- |
| 「9V 电源点亮…压降该按多少算？」（原句） | UNKNOWN | 否 | 否（0 引用） |
| 「9V 电源点亮…怎么用，压降如何计算」（等价） | ASK_STEP_KNOWLEDGE | 是 | 否（两模式均未进前 3） |
| 「整流滤波稳压如何理解」 | ASK_STEP_KNOWLEDGE | 是 | 正常 HIT |
| 「二极管为啥只能一个方向通电？」 | UNKNOWN | 否 | 否 |
| 「示教器是什么」 | UNKNOWN | 否 | 否 |

三条结论，任何验收报告都必须如实写出：

1. `DeterministicRouter` 只识别 `怎么/如何/理解/资料` 四个词，**大量真实口语问句到不了检索节点**；
2. ask_step_knowledge 节点固定 `top_k=3`，比评测集 `--k 5` 更窄，**离线指标改善不自动等于主链路改善**；
3. 因此"候选检索已上线"只能表述为"检索层候选模式可显式启用"，**不得**表述为"用户问句命中率已提升"。

## 3. 一键回退

- 回退 = 把 `rag_query_mode` 改回 `baseline`（或删除 `V2_RAG_QUERY_MODE`），**无需改代码**；
- 回退后行为必须与「从未启用候选」字节级可比（同一查询、同一授权、同一库，返回相同 chunk 序列）；
- 回退不受前一次运行状态影响（服务实例按请求构造，无进程内残留）。

## 4. 不变契约（本轮不得触碰）

- `AgentState` 7 字段；`FailCode` 10 值；主图节点名与条件边；
- 人工确认 interrupt、Checkpoint 跨进程恢复；
- 旧 RAG 显式回退 `synthetic` / `none`；
- 授权：`scope_conditions` SQL 下推、SAFE/indexed 过滤、知识点只认 VERIFIED 来源；
- 来源：`chunk_id = REAL-<doc_id>-<unit_index>` 可回查。
