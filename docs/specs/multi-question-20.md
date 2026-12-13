# multi-question-20：复杂问句识别与拆分契约

状态：已实现（RAG-MULTI-QUESTION-20）
实现位置：`src/agent/multi_question.py`（拆分）、`src/agent/nodes.py`（接线）、
`src/api/app.py`（响应层透出）

---

## 1. 契约总览

```
用户输入（可能含多个问题）
    ↓  split_questions()          ← 纯文本、可解释、无 I/O
[子问题1, 子问题2, ...]
    ↓  每个独立调用
rag_service.search(q_i)           ← 内部走 Round 19 的 assess_evidence()
    ↓  每个独立核验
rag_service.verify_citations(ids_i)
    ↓
分段回答 + 结构化披露
```

**不新增判据**：证据充分性完全由 Round 19 的 `assess_evidence()` 负责，
本模块只做「拆分 + 循环调用 + 汇总」。

## 2. 拆分契约（split_questions）

```python
split_questions(text: str, *, max_parts: int = 6) -> List[str]
```

**不变式**：
- 返回长度 >= 1；
- **单问题返回 `[原句]`**（长度 1），调用方据此走原路径 → 零回归；
- 返回的每段都非空；
- 段数 <= `max_parts`。

| 规则 | 行为 |
|---|---|
| R1 问号切分 | `?` 与 `？` 都作为分隔 |
| R2 过短回并 | 片段 < `MIN_PART_CHARS(4)` 字时并回上一段 |
| R3 枚举不拆 | 命中 `分别/各自/各是/都有哪些/各自是什么` → 整句 1 段 |
| R4 连接词引导 | 句末标点后以 `还有/另外/以及/顺便/…` 开头 → 新问题 |
| R5 上限保护 | 超过 `MAX_PARTS(6)` 段时尾部合并 |

## 3. 结构化披露字段契约（对外）

Agent turn 响应顶层字段 `sub_questions`（单问题/非知识路径为 `null`）：

```json
"sub_questions": [
  {
    "sub_query": "整流滤波稳压电路的作用是什么",
    "answerable": true,
    "reason": "OK",
    "chunk_ids": ["REAL-doc_xxx-1"],
    "answer": "依据当前课次已授权资料：…",
    "retrieved_chunk_ids": ["REAL-doc_xxx-1"]
  }
]
```

### 3.1 两个引用字段的语义（重要，避免误读）

| 字段 | 语义 | 何时为空 |
|---|---|---|
| `chunk_ids` | **已通过独立回查**的引用（可用于展示/回查） | 该子问题无证据，或检索到但核验失败 |
| `retrieved_chunk_ids` | **检索阶段拿到**的引用（真实值，不保证已核验） | 该子问题确实没检索到任何东西 |

**为什么必须区分这两个**：
如果只给一个 `chunk_ids` 并在核验失败时清空，下游会看到空数组，
**误以为「什么都没检索到」**，而实际情况是「检索到了但回查不通过」。
这两种情况的安全含义完全不同（前者是正常无答案，后者是引用异常，应告警）。

**消费者建议**：
- 展示引用 → 用 `chunk_ids`（已核验）；
- 诊断/告警 → 比较 `retrieved_chunk_ids` 与 `chunk_ids`，非空差值即「检索到但核验失败」。

### 3.2 内部核验明细

`node_exec_info.sub_question_verification` 保留核验阶段的内部结构
（含 `verified_chunk_ids`），供诊断使用，**不对外承诺稳定**。

### 3.3 硬约束

- `answerable=False` 时，`chunk_ids` **必须**为 `[]`；
- 任何子问题的 `chunk_ids` **只包含它自己那一次检索**的 chunk_id，
  不得出现其他子问题的引用；
- 每个子问题的引用必须能独立回查（doc_id + unit_index）。

## 4. 与 AgentState 契约的关系

**未修改 AgentState 的 7 个字段**。子问题明细放在：
- `node_exec_info.sub_questions`（transient，随 checkpoint 存但不进顶层状态）
- `node_exec_info.rag_search_output.sub_questions`
- HTTP 响应层直接透出 `sub_questions`

## 5. 防御式兜底

```python
try:
    sub_questions = split_questions(query)
except Exception:
    sub_questions = [query]        # 拆分失败 → 整句原路径

if len(sub_questions) > 1:
    try:
        return _ask_multi_question(...)
    except Exception:
        pass                        # 多问句路径失败 → 回退整句原路径
```

**原则**：拆分器或多问句路径的任何异常，都不得让知识问答挂掉。
多问句是**增强功能**，失败必须优雅降级到 Round 19 的单问题行为。

## 6. 授权边界

每个子问题**独立**调用 `rag_service.search()`，因此各自独立走：
- FILTER-BEFORE-RANK 的授权过滤（SAFE + indexed + 授权来源根 + material_scope）
- 各自独立的证据判定

拆分**不会**绕过任何班级/课程权限。也不存在「一个子问题借用另一个子问题的
授权结果」——每个子问题都是完整的一次独立检索。

## 7. 已知边界

1. **不做指代消解**：「那二极管呢？」不补主语（需要多轮上下文，本轮范围外）。
2. **枚举型不拆**：「分别…各…」保持 1 段（拆开丢语义）。
3. **无标点长复合句不拆**：保守策略的代价。
4. **段数上限 6**：超出尾部合并。
