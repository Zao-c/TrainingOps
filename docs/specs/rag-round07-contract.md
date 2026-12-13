# RAG Round-07 语义等价证据组契约

版本：`rag-round07-equiv/1`（`src/rag/eval/equivalence.py::CONTRACT_VERSION`）
适用：RAG-TRUST-RELEASE-07 检索评测（`evaluations/phase-05/*`、`scripts/eval_round07.py`）

---

## 1. 要解决的问题（用真实数据说话）

真实库 `assets/real/library.db` 里，**同一页内容存在多份物理副本**：同一份 PPT 导出成 pptx 与 pdf、
教案有"预览版 / 正式版 / 周次版"、习题与习题答案各存一份。

对全库 SAFE + indexed 单元按「同课程 + heading/body 归一化后完全相等」聚类，实测：

| 指标 | 数值 |
|---|---|
| 等价组总数 | 14723 |
| 含 ≥2 个成员的组 | 2658 |
| 涉及 chunk 数 | 19413 |
| 多成员组按课程 | ELEC 1683 / ROB-OP 314 / RAG-V1 310 / ROB-OFL 289 / PLAN-918 62 |

如果标注只记一个 `chunk_id`，检索命中"同内容的另一份副本"时 Recall 会变 0，被误记成检索退化；
反过来，若放宽成"标题相似 / 同页附近 / 同一份文档"就算命中，**真正的串课、同页不同小节串答案**
又会被算成命中，Recall 虚高。

## 2. 契约正文（三条同时满足才算等价命中）

| 条件 | 内容 | 失败原因码 |
|---|---|---|
| **C1 同课程** | `citation.course_code == sample.course_code`（严格相等） | `course_mismatch` |
| **C2 实际内容等价** | citation 的 heading/body 与证据组内已审计成员的 heading/body **归一化后相等** | `content_not_equivalent` |
| **C3 授权有效** | `(doc_id, course_code)` 必须被该样本 identity 的 `MaterialScope` 放行（fail-closed） | `unauthorized` |

判定顺序为 **C3 → C1 → C2**：越权引用无论内容多像都不算命中，授权护栏优先。

### C3 的判定基准（不另立口径）

直接复用 `src.library.search.scope_admits`，即 SQL 下推的 Python 镜像，保证两端口径同源：

- `scope is None` → 拒绝（"无法判定"不等于"放行"）
- `scope.internal is True` 且类型受控 → 放行（离线维护唯一凭据）
- 自称 internal 但类型不受控 → 拒绝（防伪造对象二次放行）
- 空 scope → 拒绝
- 其余：doc_ids / shared_doc_ids 成员判定，或 `course_code ∈ course_codes`

**注意（Lead 已踩过的坑）**：`MaterialScope.admits_doc(doc_id, course_code)` 的 `course_code`
必须传，否则整课程授权会被误判为不可见。

### C2 的归一化边界（刻意保守）

`normalize_text()` **只做**：

1. `unicodedata.normalize("NFKC", s)`（全角/半角、兼容字符归一，如 `ＩＲＢ２６００` → `IRB2600`）
2. 删除零宽字符与 BOM（`\u200b\u200c\u200d\ufeff\u2060`）
3. `\u3000`（全角空格）→ 半角空格
4. 连续空白折叠为单个空格，首尾去空白

**明确不做**：标点删除、同义词替换、词干化、embedding 相似度、标题包含判定、编辑距离。
因此 heading/body 只要有一个字符不同（差一个词、差一个数字、差一个小节），就**不算等价**。
这是刻意设计：宁可漏判（退回 exact 口径），也不让"相似页面"悄悄变成命中。

### 相似页面为何不算命中

以下情形**全部判为 `content_not_equivalent`**，并进入报告的 `near_miss` 单列审计：

- 同一份文档里相邻的两个 unit（同页不同小节）
- 标题相同但正文不同（例如表格续页）
- 同一文档的 heading 互为前缀（"三、测频仪的分析" vs "三、测频仪的分析（续）"）
- 内容相近但数字/参数不同（"约 0.5~0.8V" vs "约 0.6~0.9V"）

## 3. 可执行函数

```python
from src.rag.eval import equivalence as eq

groups = eq.load_evidence_groups("assets/real/library.db")   # 只读，SAFE+indexed
ok, reason = eq.is_equivalent_citation(sample, citation, scope=scope, groups=groups)

m = eq.match_citations(sample, citations, k=5, scope=scope, groups=groups)
m["expanded_expected"]   # 组内全部 chunk_id（契约口径下的可接受答案集）
m["exact_hits"]          # 与标注 chunk_id 逐字相等（旧口径，对照用）
m["equivalent_hits"]     # 满足 C1+C2+C3 的命中（新口径）
m["near_miss"]           # 相似但不等价 / 跨课程 / 越权，单列审计
m["exact_recall"] / m["equivalent_recall"]
```

| 函数 | 作用 |
|---|---|
| `normalize_text(s)` | 归一化（边界见 §2） |
| `evidence_group_key(course, heading, body)` | 等价组键 = sha256(课程 \x1f heading \x1f body 归一化) |
| `load_evidence_groups(db, course_code=None, min_chars=0)` | 从真实库构建全部等价组 |
| `group_of(chunk_id, groups)` | chunk_id → 等价组 |
| `is_equivalent_citation(sample, citation, scope, groups)` | 单条判定，返回 `(bool, reason)` |
| `match_citations(sample, citations, k, scope, groups)` | 折算为指标可用的命中结构 |
| `group_stats(groups)` | 等价组统计（写进报告，证明契约不是空转） |

## 4. 与评测指标的关系

- `Recall@K / Precision@K / MRR` 同时输出 **exact 口径**与 **equivalent 口径**，
  两者并列，差值即"副本归一化带来的口径影响"，不是模型提升。
- `near_miss` 必须逐条列出，用来证明"相似页面没有被悄悄算成命中"。
- 去重前后有效证据覆盖率：同一批数据在 `dedupe=off` / `dedupe=on` 两种服务配置下各跑一遍，
  对比 `equivalent_recall`，量化"同文副本挤压 top-k"的实际影响。

## 5. 冻结与数据契约

- `evaluations/phase-05/rag_round07_blind.jsonl` 构建后**立即冻结**，
  `frozen=true`、`frozen_at`、sha256 写入 `rag_round07_blind.frozen.json`。
- 开发期只允许读 `dev` / `val`；盲测只在 Lead 明确指令下跑一次（`.frozen_state.json` 一次性封印）。
- 历史数据集 `evaluations/phase-02|03|04` **逐字节不改写**（sha256 已核验）。
- 每条证据 `evidence_doc_id` / `evidence_unit_index` 必须 SQL 回查真实库通过，构建器
  `problems=0` 才允许写出文件。

## 6. 已知边界

1. 归一化不含语义：改写式同义证据不会被判等价（保守，可接受）。
2. 跨课程同文（course_code 不同、内容相同）**不算同组**，这是 C1 的硬性要求。
3. 等价组基于全库聚类，库更新后组键会变化；评测报告里固定记录 `contract_version` 与组统计，
   便于复核口径是否被偷换。
