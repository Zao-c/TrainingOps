# RAG 检索演进路线图（BGE-M3 + BM25 + RRF + Cross-Encoder 可插拔接口设计）

> **状态**：设计文档 / 本轮**不强制实现**、不接线主图、不引入新依赖、不下载模型、不新增付费服务。
> **Owner**：Teammate B（Phase-02 检索评测与优化）。
> **依据**：`reports/phase-02/rag_quality_baseline.md`（FTS5 OR-of-bigrams 基线）、`reports/phase-02/rag_quality_comparison.md`（同一评测集 A/B）、`src/rag/retrieval.py`（本轮可解释查询处理）。
> **真实库**：`assets/real/library.db`（530 文档 / 98,466 contexts / 4,069 知识点行 / 5 course_code，只读）。

---

## 0. 为什么需要这份路线图（不粉饰现状）

| 层 | 本轮基线 | 本轮 improved | 剩余问题（真实 stdout） |
| --- | --- | --- | --- |
| 词法检索 | `_fts_query` OR-of-bigrams，无停用词/无覆盖率下限 | 可解释查询处理（停用词、领域词典、bigram 质量、短语/AND 锚点、拒答） | 无关引用率仍 0.7810，失败样本 12/24，Q10 净变差，Q01/Q09/Q17/Q23 未解决 |
| 语义 | 无 | 无 | 口语同义问法（「大白话说说工件坐标系跟工具坐标系差在哪」）无语义扩展，纯词法必然漏召 |
| 融合 | 单一 bm25 | 单一 bm25（仅换 MATCH 表达式） | 无法同时利用精确型号匹配与语义近似 |
| 精排 | 无 | 无 | 无关引用仍进 top-5，无二次相关性判定 |
| 拒答 | 任何查询都凑满 5 条 | 3/7 正确拒答 | Q06/Q20/Q21/Q22 仍误引用，缺「最小相关度阈值」 |

**硬约束（任何后续实现都必须先过）**：AgentState 7 字段 / FailCode 10 值 / 人工确认 interrupt / Checkpoint / 旧 RAG 显式回退（synthetic/none）零回归；课程授权 `scope_conditions` SQL 下推不放宽；SAFE/indexed 过滤不放宽；`chunk_id=REAL-<doc_id>-<unit_index>` 来源可回查；NEEDS_REVIEW/BLOCKED/未检查数据不送外部模型；不读 `.env`/凭据、不改 `pg_hba.conf`、不设假 DSN。

---

## 1. 目标架构（四层，全部可插拔）

```text
              ┌──────────────────────────────────────────────────┐
 query  ────> │ L0 QueryPlan（可解释查询处理，本轮已实现 src/rag/retrieval.py）
              │   normalize / anchors / quality / abstain          │
              └──────────────────────┬───────────────────────────┘
                                     │ QueryPlan{anchors, tokens, phrases, abstain}
        ┌──────────────────────────┼──────────────────────────┐
        v                          v                          v
┌───────────────┐        ┌─────────────────┐        ┌──────────────────┐
│ L1a BM25/FTS5 │        │ L1b Dense       │        │ L1c (可选)       │
│ (现有 SQL 本体)│        │ BGE-M3 向量     │        │ 元数据/课程过滤 │
│ 稀疏精确匹配   │        │ 语义近似        │        │ (已在 SQL 内)    │
└───────┬───────┘        └────────┬────────┘        └────────┬─────────┘
        │  RankedList            │  RankedList              │
        └────────────┬───────────┴──────────────────────────┘
                     v
        ┌────────────────────────────────┐
        │ L2 Fusion: RRF (k=60)          │  rank-based, 量纲无关
        │ score(d)=Σ 1/(k+rank_i(d))     │
        └────────────────┬───────────────┘
                         v
        ┌────────────────────────────────┐
        │ L3 Rerank: Cross-Encoder       │  仅对 RRF top-N 精排
        │ (query, chunk_text) -> score   │
        └────────────────┬───────────────┘
                         v
        ┌────────────────────────────────┐
        │ L4 Abstain + Provenance        │  阈值拒答 + REAL-<doc>-<unit> 回查
        └────────────────────────────────┘
```

**关键顺序**：授权/SAFE/课程过滤**永远在召回之前下推到 SQL**（FILTER BEFORE RANK，见 `src/rag/library_service.py` 的 `_SQL_HEAD + scope_conditions`），融合与精排只处理「已经授权且 SAFE」的候选，绝不把过滤挪到事后（事后丢弃会泄漏「本来有 N 条命中」）。

---

## 2. 可插拔接口契约（Python Protocol，纯类型，本轮不实现）

```python
# 建议落点（下一轮，写作用域需重新协商）：src/rag/retrieval_plugins.py
from typing import Protocol, Sequence, Dict, Any, Optional

class QueryPlan(Dict[str, Any]):
    """L0 输出：{"query", "anchors": [...], "tokens": [...],
    "phrases": [...], "abstain": bool, "explain": {...}}"""

class RankedHit(Dict[str, Any]):
    """至少含 {"chunk_id": "REAL-<doc_id>-<unit_index>",
    "course_code", "score", "rank", "source": "bm25|dense"}"""

class Retriever(Protocol):
    name: str
    def retrieve(self, plan: QueryPlan, *, top_n: int,
                 scope_sql: str, scope_params: Sequence[Any]) -> Sequence[RankedHit]:
        """必须在 SQL 内套用 scope_sql（授权/SAFE），不得返回越权行。"""

class Fusion(Protocol):
    name: str
    def fuse(self, lists: Dict[str, Sequence[RankedHit]], *,
             top_n: int) -> Sequence[RankedHit]: ...

class Reranker(Protocol):
    name: str
    def rerank(self, query: str, hits: Sequence[RankedHit], *,
               top_k: int) -> Sequence[RankedHit]: ...

class Abstainer(Protocol):
    def should_abstain(self, query: str, hits: Sequence[RankedHit]) -> bool: ...

class RetrievalPipeline(Protocol):
    def search(self, query: str, task_version_id: str, top_k: int) -> Dict[str, Any]:
        """返回与 RealLibraryRAGService.search() 同形：
        {query, task_version_id, citations, resolved, reason, data_source,
         rag_source, rag_provenance, authz_*} —— 零 AgentState 契约改动。"""
```

### 2.1 各层实现要点

| 层 | 候选实现 | 输入 | 输出 | 不变量 |
| --- | --- | --- | --- | --- |
| L0 | `src/rag/retrieval.py`（已实现） | 原始 query | QueryPlan | `baseline_fts_query` 保留为对照；`explain()` 可审计 |
| L1a BM25 | 现有 `assets_fts match` + `bm25()` | QueryPlan.phrases/tokens | RankedList | **不改 `src/library/search.py`**；SQL 内 SAFE/授权下推 |
| L1b BGE-M3 Dense | 本地 BGE-M3（多向量：dense+sparse+colbert）或等价离线索引 | QueryPlan 归一文本 | RankedList | 只索引 **SAFE+已授权根** 的 contexts；chunk_id 必须映射回 `REAL-<doc_id>-<unit_index>`；NEEDS_REVIEW/BLOCKED/未检查**不得入索引、不得送外部模型** |
| L2 RRF | `score(d)=Σ 1/(k+rank_i(d))`，k=60（真实库 `doc_ba1a7022eb35055a-12` 第6章讲的就是这个公式） | 多路 RankedList | 融合 RankedList | 与分数量纲无关、无需调参；保留各路来源便于解释 |
| L3 Cross-Encoder | 本地 Cross-Encoder（或轻量规则reranker 作为降级） | query + RRF top-N 的 `context_text` | Top-K | **只对已授权 SAFE 候选打分**；失败/未配置时显式降级为 RRF 结果并标注 `reranker=unavailable`，绝不静默假装精排过 |
| L4 Abstain | `min_score` 阈值 + `NO_ANSWER_MARKERS` + 无锚点 | 精排结果 | citations / 拒答 | 拒答时 `citations=[] / resolved=False / reason=NO_AUTHORIZED_EVIDENCE / data_source=none`，不虚构来源 |

### 2.2 与现有 runner / 主图的集成点（唯一、最小）

`src/rag/eval/runner.py` 已经有「进程内替换 `libsvc._fts_query`」的 A/B 注入点；下一轮把它扩展为「替换整个 `RetrievalPipeline`」：

- `--mode baseline` → `_fts_query`（今日基线）
- `--mode improved` → `src/rag/retrieval.build_fts_query`（本轮）
- `--mode hybrid` → `RetrievalPipeline(RRF(BM25, BGE-M3))`（下一轮，需另立任务/写作用域）
- `--mode hybrid_ce` → 再挂 `CrossEncoderReranker`

**主图接线条件（缺一不可）**：① 同一评测集 24 条 A/B，`cross_course_error_citations` 不上升、无答案拒答不退化、返回引用数不增加；② 净变差样本为 0（本轮还有 Q10）；③ 延迟在生产后端稳态重测（本轮 NOT CONFIRMED）；④ Lead 复核 AgentState 7 字段 / FailCode 10 值 / 主图节点 / interrupt / Checkpoint / 旧 RAG 显式回退零回归；⑤ 不引入付费服务与模型下载（BGE-M3/Cross-Encoder 若需下载模型须先获用户授权，本轮一律不做）。

---

## 3. 评测与验收口径（沿用本轮，不另起炉灶）

- 数据集：`evaluations/phase-02/rag_quality_golden.jsonl`（24 条，6 类，17 正 / 3 负 / 4 无答案，逐条 SQL 回查 + `resolve_material_scope` 实测）。
- 指标：`src/rag/eval/metrics.py`（Recall@K / Precision@K / MRR / 无关引用率 / **跨课程错误引用按 course_code** / 延迟）。
- 红线（`tests/unit/test_rag_retrieval_ab.py` 已锁住）：授权零回归、拒答不退化、不以召回数量代替相关性、来源可回查。
- 延迟：本机 `perf_counter` 波动大（B/C/Lead 三方 p95 = 84.7 / 323.1 / 87.1 ms），**统一 NOT CONFIRMED / 需生产后端重测**，不得写进「优化有效」结论。
- 新增层必须自带 `explain()`：每一路召回的 rank、RRF 贡献、精排分数、拒答原因都可打印复核（与 `src/rag/retrieval.explain()` 同风格）。

---

## 4. 分阶段落地（建议，均需 Lead 立任务）

| 阶段 | 内容 | 前置 | 退出条件 |
| --- | --- | --- | --- |
| P0（本轮已完成） | 评测集 + 基线 + 可解释词法改进 A/B + roadmap | — | 已交付 |
| P1 | 修 Q10/Q09 类口语计算型问法：扩 `DOMAIN_TERMS` 别名（9V/LED/压降/限流/二极管结构）、增加 `min_relevance` 阈值拒答 Q06/Q20/Q21/Q22 | 无新依赖 | 同一评测集净变差样本 0、拒答准确率 ↑、cross_course_error 仍 0 |
| P2 | `Retriever`/`Fusion`/`Reranker` Protocol + 纯内存 RRF 参考实现（用两路「BM25 与短语 BM25」模拟，不引入模型） | P1 | Runner 能跑 `--mode hybrid`，指标不低于 P1 |
| P3 | 本地 BGE-M3 离线索引（仅 SAFE+授权根），chunk_id 回查映射，RRF 融合 | 用户明确授权模型/依赖、另立写作用域 | 口语同义问法（Q01/Q17/Q23）Recall 提升，红线不破 |
| P4 | 本地 Cross-Encoder 精排 + 不可用显式降级 | P3 | 无关引用率进一步下降，延迟在生产后端重测 |
| P5 | Lead 评估主图接线 + 全量 pytest + 真实 HTTP 验收 + 文档收口 | P1–P4 全绿 | 按 §2.2 五个条件逐项签字 |

**任何阶段失败**：保留 `baseline_fts_query` 为默认，改进只留在评测框架内，不接线、不宣布有效。旧 RAG 显式回退（`synthetic` / `none`）与 `V2_RAG_SOURCE` 语义不得改动。

---

## 5. 明确不做（本轮已遵守，后续继续遵守）

- 不改 `src/library/search.py` 的 `_fts_query` 本体、不改 `src/rag/library_service.py`（A 拥有）、不改 `src/authz` / `src/contracts` / `src/api` / `src/agent` / `docs/HANDOFF.md` / `learning/` / `scripts/accept_*`。
- 不改 LangGraph 主图、不新增/删 AgentState 字段、不动 FailCode 10 值、不改人工确认 interrupt 与 Checkpoint。
- 不把 NEEDS_REVIEW / BLOCKED / 未检查数据送外部模型；不读 `.env` / 凭据文件；不改 `pg_hba.conf` 跳过口令；不设假 DSN；PG 集成如实 NOT PERFORMED。
- 不新增付费服务、不下载模型、不装新依赖（BGE-M3 / Cross-Encoder 属 P3/P4 且须先授权）。
- 不删测试、不弱化断言；不用「多召回」冒充相关性提升。

---

## 6. 关联产物

| 文件 | 关系 |
| --- | --- |
| `src/rag/retrieval.py` | L0 可解释查询处理（本轮实现） |
| `src/rag/eval/metrics.py` / `runner.py` | 评测口径与 A/B 注入点 |
| `scripts/eval_rag_quality.py` | `--mode baseline|improved` 可重复执行 |
| `reports/phase-02/rag_quality_baseline.md` | 官方基线 |
| `reports/phase-02/rag_quality_comparison.md` | 本轮 A/B（含延迟 NOT CONFIRMED 裁决） |
| `tests/unit/test_rag_retrieval_ab.py` | 红线契约测试（16 passed） |
