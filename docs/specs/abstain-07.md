# abstain-07：无答案拒答与证据充分性判据

状态：已实现（RAG-TRUST-RELEASE-07 / task-1）
实现位置：`src/rag/retrieval.py`（判据）、`src/rag/library_service.py`（接线）

---

## 1. 契约

### 1.1 唯一判据入口

```python
assess_evidence(query, hits, *, plan=None, corpus_df=None) -> dict
```

- **baseline 与 multipath 必须调用同一个函数**。禁止任何路径复制一份判据。
- `should_abstain(...)` 保留为对外稳定入口，内部**委托** `assess_evidence`。
- `corpus_df: Callable[[str], int]` 由调用方注入：
  - 服务层：`RealLibraryRAGService._evidence_df_probe(con)`（真实授权 SQL 统计）；
  - 单测：纯内存映射，无需数据库。
  - 返回 `0` 表示「授权范围内一次都没出现」，这是判定 NO_AUTHORIZED_EVIDENCE 的硬证据；
    返回 `-1` 表示查询失败（未知），判据会忽略它，**只有明确的 0 才构成证据**。

### 1.2 返回结构（可审计）

```python
{
  "abstain": bool,
  "reason": "NO_AUTHORIZED_EVIDENCE" | "INSUFFICIENT_EVIDENCE" | "HAS_EVIDENCE",
  "code": str,                      # 具体判据代码，见下表
  "n_hits": int,
  "anchors": [...],
  "no_answer_marker_hit": bool,
  "entities": [...],                # 抽出的硬实体
  "entity_df": {entity: int},       # 各实体在授权库的 DF
  "entity_in_candidates": {entity: bool},
  "model_phrases": [...],           # 完整型号串
  "unknown_terms": [...],           # 自然边界未知术语
  "detail": Any,                    # 触发判据的具体片段
}
```

### 1.3 两档 reason 的语义（严格区分）

| reason | 含义 | 判据 |
|---|---|---|
| `NO_AUTHORIZED_EVIDENCE` | 授权范围内**根本没有**相关资料 | 无候选；或查询的实义内容 bigram 在授权库中**全部** DF=0 |
| `INSUFFICIENT_EVIDENCE` | **有相关资料但不足以支撑具体结论** | 主题词在库中存在（DF>0），但核心限定（型号/报警码/复合专名）不存在或未被候选覆盖 |
| `HAS_EVIDENCE` | 可回答 | 全部判据通过 |

「主题是否存在」的判定**必须基于授权语料**，不得基于本次候选：
候选条数随 top_k 变化（baseline 20 条 / multipath 30 条），基于候选会让同一问句在
两条路径上判出不同档位。

### 1.4 判据代码

| code | 触发条件 |
|---|---|
| `NO_CANDIDATES` | 无候选 |
| `ENTITY_NOT_IN_CORPUS` | 含数字的 ASCII 硬实体 DF=0 |
| `MODEL_NOT_IN_CORPUS` | 完整型号串（含空格拼写）在库中不存在 |
| `TERM_NOT_IN_CORPUS` | 两端自然边界的未知复合术语（长度≥4） |
| `MARKER_NOT_IN_CORPUS` | 命中辅助标记且无领域锚点、无精确匹配 |
| `OUT_OF_CORPUS_ENTITY` | 主语位置/被限定位置上的名词性库外实体 |
| `NOVEL_TERM_NOT_IN_CORPUS` | 连续稀有 bigram 组成的新词跨度 |
| `ENTITY_NOT_IN_CANDIDATES` | 实体在库中存在但候选正文没有 → INSUFFICIENT_EVIDENCE |
| `HAS_EVIDENCE` | 通过 |

## 2. 判据原理

### 2.1 为什么不能「top_k 有 K 条就回答」

FTS5 OR-of-bigrams 会把长问句展开成十几个通用词，任何主题相关的页面都能凑满 K 条。
实测：`液氮杜瓦瓶的真空度多久返厂做一次检漏` 靠「真空」「一次」「多久」命中
「分压计算只做一次熟悉的电阻分配」—— 主题无关，却凑满 3 条。

因此判据必须是**证明式**的：必须证明候选覆盖了查询的具体限定，而不是排除式地
列出几种明显无答案的形态。

### 2.2 稀有 bigram 跨度（核心判据）

索引中每个中文 bigram 是真实词元。真实词的相邻 bigram 都会在语料出现；
虚构复合专名的内部 bigram 几乎不出现。

```
DF(bigram) <= RARE_BIGRAM_DF(50) 的 bigram 连续合并
+ 长度 >= NOVEL_SPAN_MIN_CHARS(3)
+ 起点为 CJK 段首 / 紧跟限定词 / 含中英混排
+ 跨度内并非「所有 bigram 都真实」（排除真实词拼接）
+ 整句不含真实存在的硬实体
→ 新词跨度 → 拒答
```

### 2.3 真实编号优先（P0 保护）

若整句含「语料中真实存在的硬实体」（10036 / 9V / IRB2600），稀有片段只是真实编号
周围的中文措辞，**不得据此拒答**。真实编号的存在性由 `ENTITY_NOT_IN_CORPUS` 负责。

失败案例（修复前）：`报警码 10036 是什么意思` —— 「报警码」两字组合语料少见被判成
新词，把真实问句误拒为 0 条，而 10036 的 DF=4 真实存在。

### 2.4 阈值标定依据

| 参数 | 值 | 依据 |
|---|---|---|
| `MIN_UNKNOWN_TERM_CHARS` | 4 | 阈值 3 会把跨词碎片（「上流」「入流」）当库外术语误拒正例；阈值 4 + 两端自然边界时，phase-02/03 的 46 条正例零误拒 |
| `NOVEL_SPAN_MIN_CHARS` | 3 | 低于 3 的连续稀有片段几乎都是口语跨词碎片 |
| `RARE_BIGRAM_DF` | 50 | 在 phase-02/03（46 正例 / 14 负例）上扫描得出；对语料规模敏感，换库需重标定 |
| `MIN_CORPUS_UNITS_FOR_NOVEL_TERM` | 500 | 低于此片段数时不启用新词跨度判据（fail open）。合成小库 7 片段时该判据会误拒正常问句 |

**纪律**：标定只使用 `evaluations/phase-02`、`evaluations/phase-03` 与自写探针，
**未读取**任何盲测集；代码中不含任何具体问句/评测 ID/doc_id/chunk_id。

## 3. 接线要求（library_service）

```python
# multipath 分支
verdict = RET.assess_evidence(query, reps, plan=plan,
                              corpus_df=self._evidence_df_probe(con))
if verdict["abstain"]:
    self._abstain_reason = str(verdict.get("reason") or "")
    return [], obs

# baseline 分支：先取候选，再判定，只有 abstain 才清空
_verdict = RET.assess_evidence(q, [dict(r) for r in raw_rows], plan=_plan,
                               corpus_df=self._evidence_df_probe(con))
extra_obs["rag_multipath_abstain"] = _verdict
if _verdict.get("abstain"):
    citations = []
    self._abstain_reason = str(_verdict.get("reason") or "")
```

**硬约束**：不拒答时 citations 必须与修复前**逐字节一致**（判据只决定「是否清空」，
不得改变召回顺序、条数或去重逻辑）。

**观测字段**：`rag_multipath_abstain` 在 baseline 与 multipath 下都会写入，
包含完整可审计信息。

## 4. 验证矩阵

| 场景 | 期望 | 实测 |
|---|---|---|
| 正常问句（10 条，baseline + multipath） | 全部 n≥1 | 10/10 零误拒 |
| 无答案（7 条，两路径） | 全部 n=0 | 7/7 拒答 |
| 两档 reason 区分 | 液氮杜瓦瓶 → INSUFFICIENT_EVIDENCE | 一致 |
| 清空词表后拒答 | 尽可能靠泛化 | 5/6（股票K线图为已知风险） |
| baseline 召回语义 | 不拒答时逐字节不变 | 已锁测试 |

## 5. 已知风险

1. **多问句型误拒 1/7**：`实验课上分几组、各担任什么角色？测电压和测电流时表笔应该怎么接？`
   —— 一句话 3 个子问题且无具体实体名；修复需引入问句拆分，风险大于收益，故不修。
2. `股票K线图怎么分析`：清空词表后泄漏。稀有跨度被真实 bigram（股票/线图）切断，
   单字母 K 的 DF=245 无法作判据。保留词表时正确拒答。
3. `RARE_BIGRAM_DF` 对语料规模敏感，换库需重新标定。
4. 每条查询增加若干次 DF 探针（带缓存），有轻微延迟开销。
5. **实体在库中存在但未被候选覆盖时不拒答**（仅记观测字段）：这是刻意的取舍，
   避免把「排序没排到」误判成「没有依据」。若后续要收紧，应先改进排序召回，
   而不是在拒答层加严。
