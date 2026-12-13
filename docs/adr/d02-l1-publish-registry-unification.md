# V2-D02 架构说明：任务发布与 RAG 数据源统一（L1）

> 面向：接手本项目的工程师
> 目标：讲清「教师发布的任务」与「学生问 AI 时能检索到哪些资料」之间那条链路上，
> 一共有几层判定、每层读什么数据、为什么原来会断、现在怎么接上。

---

## 一、问题一句话

教师发布任务写进**核心库**，但 RAG 判断"这个任务发布了没"读的是**资产库**。
两张同名表、两个数据库、没有同步机制 —— 于是教师刚发布的任务，在 RAG 眼里"不存在"，
学生就该课次问 AI 时被拒绝。

---

## 二、三层判定：谁在读什么

学生提问时会带着一个 `task_version_id`（课次版本号）。这个号要过三道关：

```
学生提问（task_version_id = TV-abc123）
        |
        v
+---------------------------------------------+
| 第 1 层：班级白名单                            |
| 问题：这个班有没有资格碰这个版本？              |
| 修复前读：合成语料注册关系（derive_allowed_task_versions） |
|           实测 C1 只有 ['TV-SYN-001']         |
| 修复后读：真实发布记录优先，查不到才回退合成     |
+---------------------------------------------+
        | 通过
        v
+---------------------------------------------+
| 第 2 层：发布资格闸门                          |
| 问题：这个版本发布了没？发布给哪些班？          |
| 修复前读：资产库 assets/real/library.db 的 published_tasks |
| 修复后读：核心库（可注入注册表，生产注入 session） |
+---------------------------------------------+
        | 通过
        v
+---------------------------------------------+
| 第 3 层：MaterialScope + SAFE 过滤            |
| 问题：这个班能看哪些课程/文档？内容安全吗？      |
| 状态：本轮未改动，保持原样                      |
+---------------------------------------------+
        | 通过
        v
   检索授权资料 -> 返回可回查引用
```

---

## 三、三个根因（为什么修一个不够）

### 根因 1：第 1 层读的是合成语料，不是真实发布记录

```python
# 修复前 library_service.py:558-561
self._allowed_task_versions = frozenset(
    CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())
```

实测这个函数对 C1 只返回 `['TV-SYN-001']` —— 这是**合成演示语料**里的注册关系，
不是真实发布记录。教师新发布的 `TV-<hash>` 不在这份名单里，**第 1 层就抛 FAIL_AUTHZ**，
第 2 层闸门**一次都没被调用**。

这是最深的一层：只修第 2 层的数据源，新任务仍然进不来。

### 根因 2：第 2 层读错库

```python
# 修复前
self._published_tasks = PublishedTaskRegistry(self.db_path)   # db_path = 资产库
```

而 D-01 的教师发布写进的是核心库（SQLAlchemy `published_tasks`，含 `status` 列）。
资产库那张表是旧 8 列 schema、只有 1 行历史数据。

### 根因 3：异常被吞，拒绝理由不可见

```python
# 修复前 src/agent/nodes.py
except Exception as exc:   # 把 ContractError 也吞了
    return _error(state, ContractError(FailCode.FAIL_LLM_ROUTE, ...))
```

发布闸门抛的 `FAIL_NOT_FOUND("任务未发布")` 被包装成 `FAIL_LLM_ROUTE`，
最终 `retrieval_status = NO_AUTHORIZED_MATERIAL`、`failure_kind = RETRIEVAL_MISS`。
用户和审计都无法区分"没发布"和"没检索到"。

---

## 四、修复方案

### 4.1 可注入只读注册表（`src/rag/publish_registry.py`）

三个实现，统一接口 `published_classes(task_version_id) -> frozenset | None`：

| 实现 | 用途 | 语义 |
|---|---|---|
| `CoreSessionPublishRegistry` | **生产** | SQLAlchemy session 读核心库，**只认 `status='published'`**（`None` 视为 published，兼容历史行） |
| `AssetSqlitePublishRegistry` | 兼容既有测试/合成环境 | 读资产库 sqlite；**有 `status` 列时只认 published**，无该列时不过滤（历史 schema 兼容） |
| `UnavailablePublishRegistry` | 显式不可用 | 恒返回 `None` -> 下游 fail-closed |

**关键设计**：`None`（无法确定）与 `frozenset()`（确定未发布）语义不同，下游处理也不同。

### 4.2 第 1 层的三条硬约束

```python
# 真实记录命中且属本班        -> 放行
# 真实记录存在但属别班        -> FAIL_AUTHZ，绝不回退合成白名单放行
# 真实记录不可用（None）      -> fail-closed 不回退
# 只有确定查无（空集）        -> 才回退合成白名单（保持既有 TV-SYN-001 回归）
```

**为什么"属别班不能回退"很重要**：如果回退，跨班学生可能因为合成白名单里有这个版本
而意外通过 —— 那是安全倒退。

### 4.3 生产装配（`src/api/app.py`）

```python
rag_service = build_rag_service(
    self.rag_source, ctx, db_path=self.library.db_path,
    material_scope=material_scope,
    query_mode=self.rag_query_mode,
    publish_session_factory=self.Session)   # <- 指向核心库
```

**不传这个参数，注册表会回退到资产库，L1 就等于没修。** 这是生产装配的唯一开关。

### 4.4 异常透传（`src/agent/nodes.py`）

```python
except ContractError as exc:
    return _error(state, exc)      # 契约错误是判定结果，必须透传
except Exception as exc:
    return _error(state, ContractError(FailCode.FAIL_LLM_ROUTE, ...))  # 真故障才降级
```

---

## 五、可观测字段（独立验收依赖）

`/api/agent/turn` 响应新增三个只读字段：

| 字段 | 含义 | 用途 |
|---|---|---|
| `rag_task_version_id` | 本轮实际注入的课次版本 | 断言"学生问的确实是刚发布的任务" |
| `rag_layer1_check` | 第 1 层判定：`real_publish` / `synthetic_fallback` / `denied` | 证明新任务**通过了**第 1 层 |
| `rag_publish_check` | 第 2 层判定：`PUBLISHED_AND_AUTHORIZED` / `NOT_PUBLISHED` / `PUBLISHED_TO_OTHER_CLASS`，含 `registry.registry_kind` | 证明注册表真的指向 `core_session` |

**没有这三个字段，L1 修没修好是测不出来的** —— 因为学生可能一直在问旧任务 TV-SYN-001，
检索当然正常，看起来"没问题"。

---

## 六、为什么既有安全回归全绿却仍有这个洞

这是本项目最值得记住的教训：

既有 D6/D7 测试用 `UNPUBLISHED_TV = "TV-SYN-OTHER-CLASS"` 做负例。
但该版本**在合成语料里存在**（`src/rag/seed.py` 明确保留为负例），
所以它能通过第 1 层、走到第 2 层 —— 测试"看起来"验证了闸门。

真实生产任务的 `TV-<hash>` 在合成语料里**不存在**，第 1 层就拦了，第 2 层永不执行。

**测试负例与生产场景不同形** = 盲区。

**已补测**：`tests/unit/test_d02_r2_blindspot.py` 用**真实 publish 流程**产生的
`TV-<hash>` 做负例，形态与生产一致。

---

## 七、一句话总结

> 修 L1 不是"换个数据库连接"，而是要同时改**三层的口径**，
> 并且保证「新任务能进来」和「未发布/跨班仍被拒绝」**同时成立**。
> 只验其中一个，都会得到假通过。
