# Phase 01 / A2 — 业务数据库版本化迁移（真实执行证据）

日期：2026-11-08（第十轮）  
结论：**迁移机制已建立并在真实 PostgreSQL 16.9 上执行通过**。不是本地替代品。

## 1. 解决的真实问题

第九轮之前，两套 schema 都靠 `Base.metadata.create_all()` 生成。`create_all` 的行为是：
表不存在就建，**表已存在就什么都不做**。于是对一个已经有数据的库：

- 加一列 → 静默不生效，代码读不到字段，报错发生在很远的地方；
- 没有任何记录说明「这个库到底执行过哪些 DDL」；
- 无法回退，也无法在部署前预演。

这不是理论问题：第九轮把 `v2_pg_itest` 从 SQLite 迁到 PostgreSQL 时，唯一
能保证 schema 正确的方式是 `drop_all()` + 重新 `create_all()`——**会删掉全部数据**。

## 2. 设计：两个上下文、两条独立历史

| 域 | Base | 版本表 | revision 目录 |
| --- | --- | --- | --- |
| core（Agent/训练事实） | `src/persistence/db.py::Base` | `alembic_version_core` | `migrations/versions/core/` |
| business（异常/核验/预约） | `src/business/db.py::Base` | `alembic_version_business` | `migrations/versions/business/` |

**为什么必须分开**：如果共用一个 `alembic_version`，只要一侧升级过，另一侧就
会认为「版本已经是 head」，从而**静默不建表**。两个上下文各有 DeclarativeBase、
互不 import，让它们共享一个版本指针等于让一方替另一方签署 DDL 授权。

**URL 永不入库**：`alembic.ini` 里 `sqlalchemy.url` 留空；URL 由
`src/persistence/migrate.py` 在运行时通过 `src/persistence/target.py` 注入
（`V2_PG_CORE_DSN` / `V2_PG_BIZ_DSN`，未设置则退回 SQLite）。

## 3. 真实执行记录

### 3.1 生成基线（autogenerate，对空库）

```
$ .venv/Scripts/python.exe -m alembic -x db=core revision --autogenerate -m "baseline core schema"
Generating migrations/versions/d962b85a378c_baseline_core_schema.py ...  done
EXIT=0

$ .venv/Scripts/python.exe -m alembic -x db=business revision --autogenerate -m "baseline business schema"
Generating migrations/versions/92c3f41da314_baseline_business_schema.py ...  done
EXIT=0
```

### 3.2 应用迁移（真实 PostgreSQL）

```
$ V2_PG_CORE_DSN=...v2_pg_core V2_PG_BIZ_DSN=...v2_pg_biz .venv/Scripts/python.exe scripts/migrate.py upgrade
core -> d962b85a378c
business -> 92c3f41da314
EXIT=0
```

`scripts/migrate.py status`（EXIT=0）：

```json
{ "core":     {"revision": "d962b85a378c", "head": "d962b85a378c", "at_head": true,
               "url": {"backend": "postgresql", "user": "v2admin", "host": "127.0.0.1",
                       "port": 5433, "database": "v2_pg_core"}},
  "business": {"revision": "92c3f41da314", "head": "92c3f41da314", "at_head": true,
               "url": {"backend": "postgresql", "user": "v2admin", "host": "127.0.0.1",
                       "port": 5433, "database": "v2_pg_biz"}} }
```

真实建表结果（`information_schema.tables`，非推测）：

```
core 7 [alembic_version_core, audit_records, difficulty_records, enrollments,
        material_refs, published_tasks, training_runs]
biz 10 [alembic_version_business, anomaly_reports, anomaly_verifications,
        audit_anomalies, audit_bookings, audit_verifications, bookings, equipment,
        repair_tickets, verification_records]
```

### 3.3 测试（真实命令与输出）

```
$ .venv/Scripts/python.exe -m pytest tests/unit/test_migrations.py -q -o addopts=""
7 passed in 1.98s                    # 迁移机制（SQLite 临时文件）

$ V2_PG_MIG_DSN=postgresql://...@127.0.0.1:5433/postgres \
  .venv/Scripts/python.exe -m pytest tests/integration/test_migrations_pg.py -q -o addopts=""
3 passed in 7.55s                    # 真实 PostgreSQL 建库/建表/回滚
```

用例覆盖：

| 用例 | 证明什么 |
| --- | --- |
| `test_histories_are_separate_and_never_empty` | 两条历史独立，revision id 不共用 |
| `test_upgrade_then_downgrade_round_trip` | upgrade 建表、downgrade 到 base 能删干净 |
| `test_stamp_adopts_existing_schema_without_ddl` | **既有数据保留**：对 create_all 建的库只写版本行、不执行 DDL，数据仍在 |
| `test_upgrade_is_idempotent_and_keeps_rows` | 重复 upgrade 不删数据、不重复插入（1 行仍是 1 行） |
| `test_describe_never_leaks_password` | 健康检查输出不含口令 |
| `test_upgrade_creates_real_tables_in_both_contexts` | 两域在**同一 PG 库**里各自建表、各写各的版本表 |
| `test_stamp_keeps_existing_rows` | PG 上真实跑 create_all → stamp，`training_runs` 行数 ≥1 |
| `test_failed_migration_rolls_back_and_keeps_revision` | **升级失败处理**：坏 revision 抛错后，版本号仍是上一个好版本 |

## 4. 初始化流程（新环境怎么起库）

```bash
# 1. 起 PostgreSQL（本机 D:\pg\start_pg.bat，端口 5433）
# 2. 设 DSN（绝不提交到仓库）
export V2_PG_CORE_DSN="postgresql+psycopg://USER:PW@127.0.0.1:5433/v2_pg_core"
export V2_PG_BIZ_DSN="postgresql+psycopg://USER:PW@127.0.0.1:5433/v2_pg_biz"
# 3. 建表
.venv/Scripts/python.exe scripts/migrate.py upgrade
# 4. 确认
.venv/Scripts/python.exe scripts/migrate.py status
```

### 已有库（create_all 时代建的）怎么接管

```bash
.venv/Scripts/python.exe scripts/migrate.py stamp   # 只写版本行，不执行任何 DDL
```

`stamp` 是安全阀：它把「这个库已经具备基线 schema」这件事记录下来，
**一行数据都不动**。之后 `upgrade` 只会应用基线之后的增量迁移。

### 回退

```bash
.venv/Scripts/python.exe scripts/migrate.py downgrade --kind core --revision -1
```

## 5. `create_all` 为什么保留

`init_db()` 依旧是临时 SQLite 库和 **230 个测试**的引导路径，没有被替换。
真实部署走 `upgrade`。两者共享同一份 `Base.metadata`，所以不会漂移——
`autogenerate` 正是拿 `Base.metadata` 与真实库对比来产出迁移的。

## 6. 本段真实踩的坑（保留供后续参考）

1. **autogenerate 在含 Checkpoint 表的库里生成 `DROP TABLE`**：LangGraph 的
   `checkpoints` / `checkpoint_blobs` / `checkpoint_writes` / `checkpoint_migrations`
   不属于本域 metadata，Alembic 判定「该删」，直接生成 `op.drop_table(...)`。
   修复：`migrations/env.py` 加 `_include_object` 过滤 `checkpoint_*` 与
   `alembic_version_*`，并且 autogenerate 一律对**空库**执行。
   教训：**autogenerate 必须先隔离数据库，否则生成的迁移会删别人的数据。**
2. `AttributeError: str object has no attribute values`：`env.py` 里 `VERSION_TABLE`
   是字符串，`src/persistence/migrate.py` 里同名常量是 dict。修复：env.py 另立
   `ALL_VERSION_TABLES` 元组。教训：同名常量跨文件类型不同，不要假设。
3. `history` 返回空：`_config()` 只设了 `script_location`，`ScriptDirectory` 扫不到
   `versions/core/`。修复：`_config()` 里显式设 `version_locations`。
4. `psycopg.ProgrammingError: the last operation did not produce records`：对
   `DROP DATABASE` 调 `.fetchall()`。修复：只在 `cur.description` 非空时取行。
5. Alembic `DeprecationWarning: No path_separator found`：路径含空格（本项目路径
   就有）时会被错误切分。修复：`alembic.ini` 加 `path_separator = os`。
