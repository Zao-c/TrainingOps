# migrations/ — 两个 bounded context 的版本化 DDL

Round 10 / A2。第九轮之前所有表都靠 `Base.metadata.create_all()` 建立：新库能用，
已有数据的库加列却会**静默无效**，也没有"哪些 DDL 已执行"的记录。

## 为什么有两套历史

`src/persistence`（核心域）与 `src/business`（业务域）各自拥有独立的 DeclarativeBase，
互不 import。共用一个 `alembic_version` 表会让一侧的 revision 静默授权另一侧建表，
所以版本表按域分开：

| 域 | metadata | 版本表 | revision 目录 |
| --- | --- | --- | --- |
| core | `src.persistence.db.Base` | `alembic_version_core` | `migrations/versions/core/` |
| business | `src.business.db.Base` | `alembic_version_business` | `migrations/versions/business/` |

## URL 从不写进仓库

`alembic.ini` 的 `sqlalchemy.url` 为空。运行时由 `src/persistence/migrate.py`
通过 `src/persistence/target.py` 解析：设了 `V2_PG_CORE_DSN` / `V2_PG_BIZ_DSN`
就是 PostgreSQL，没设就退回旧的 SQLite 行为。

## 命令

```bash
# 状态（不改任何东西）
.venv/Scripts/python.exe scripts/migrate.py status

# 升级到最新（真实 PG 或 SQLite 都走同一条命令）
.venv/Scripts/python.exe scripts/migrate.py upgrade --kind core
.venv/Scripts/python.exe scripts/migrate.py upgrade --kind business

# 采纳一个由 create_all 建立的旧库（只写版本行，不执行 DDL）
.venv/Scripts/python.exe scripts/migrate.py stamp --kind core

# 回滚一步（用于验证 downgrade 真实可用）
.venv/Scripts/python.exe scripts/migrate.py downgrade --kind core
```

## 与 create_all 的关系

`create_all` 保留：它仍是临时 SQLite 库与单元测试的引导方式，且第九轮的 223 个
测试依赖它。真实部署跑 `upgrade`；老库用 `stamp` 采纳。
