# -*- coding: utf-8 -*-
"""V2-D02 / L1：任务发布记录的**可注入只读注册表**（统一权威数据源）。

业务问题（L1 缺陷）
------------------
D-01 把教师发布任务写进**核心库**（SQLAlchemy 的 published_tasks 表，
见 src/tasks/publish.py）；而 RAG 的发布资格判定却读**资产库**
（assets/real/library.db 的同名表）。两张表、两个库、没有任何同步机制，
于是：

    教师发布新任务 TV-<hash>
        -> 学生就该课次提问
            -> RAG 查资产库 published_tasks：查不到
                -> fail closed 拒绝（正确方向，但错误结论）

学生明明有合法发布的任务，却拿不到授权资料。这不是授权放宽问题，
而是**数据源分裂**问题：同一个业务事实被记在两个地方，读的一方读错了地方。

设计：统一接口 + 可注入实现（绝不双写）
--------------------------------------
本模块只提供**只读**注册表，统一接口一个方法：

    published_classes(task_version_id) -> frozenset[str] | None

返回语义（这是 fail-closed 的根基，三个实现必须一致）：
  * frozenset({...})  -> 确定已发布，且发布给这些班级（可能是空集见下）
  * frozenset()       -> 确定**未发布**（数据源可读、确实没有这一行）
  * None              -> **无法确定**（数据源不可用 / 打不开 / 表缺失 / SQL 失败）

"无法确定" 与 "确定未发布" 必须可区分：前者意味着部署/配置有问题，
后者是正常业务结论。两者在下游**都导致拒绝**（fail closed），
但对外可见的诊断信息不同（见 unavailable_reason / describe()）。

三个实现
--------
1. CoreSessionPublishRegistry  —— 核心库（SQLAlchemy session），**生产权威源**
2. AssetSqlitePublishRegistry  —— 资产库 sqlite（兼容既有测试与合成环境）
3. UnavailablePublishRegistry  —— 显式不可用（装配失败时用，fail closed）

为什么用「可注入」而不是「改路径」
--------------------------------
把 db_path 换掉只是把分裂点挪了个位置：生产要核心库、既有测试要资产库，
写死任何一个都会打破另一方。注册表作为**构造参数**注入，装配层
（src/api/app.py）决定生产用哪个，测试决定测试用哪个，业务层
（RealLibraryRAGService）只依赖接口。这样：
  * 既有调用点 PublishedTaskRegistry(db_path) 完全不变（向后兼容）
  * 生产装配显式注入核心库注册表
  * 测试可以注入任意实现（含故障注入的不可用版）

安全铁律
--------
* **只读**：绝不写任何库。核心库实现只发 SELECT；资产库用 mode=ro。
* **不双写**：发布事实只有核心库一个权威写入点，本模块不承担写职责。
* **草稿不可见**：核心库只认 status='published'。D-01 的草稿行
  （status='draft'，task_version_id 还是占位值 TV-DRAFT-<task_id>）
  **绝不能**被当成已发布 —— 否则教师还没发布，学生就能检索到内容。
  注意 None 视为 published：迁移前的历史行没有该列值，而一行能出现在
  该表里的历史原因就是它已被发布（与 repository.get_lesson_task
  第零段草稿隔离的口径严格一致）。
* **跨班不放行**：本模块只回答"发布给哪些班"，班级授权判定仍由调用方
  用 ctx.has_class() 做，绝不在这里合并两个判断。
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any, FrozenSet, Optional

#: 核心库 published_tasks 的「已发布」状态值（冻结字符串，见 src/tasks/publish.py）。
STATUS_PUBLISHED = "published"

#: 注册表可用性状态（供诊断面使用，冻结字符串）。
REGISTRY_AVAILABLE = "available"
REGISTRY_UNAVAILABLE = "unavailable"

#: 不可用原因码（冻结字符串，便于断言与运维排查）。
REASON_NO_TASK_VERSION = "NO_TASK_VERSION_ID"
REASON_NO_DATASOURCE = "NO_DATASOURCE_CONFIGURED"
REASON_DRIVER_MISSING = "SQLALCHEMY_DRIVER_MISSING"
REASON_FILE_NOT_FOUND = "DATABASE_FILE_NOT_FOUND"
REASON_OPEN_FAILED = "DATABASE_OPEN_FAILED"
REASON_TABLE_MISSING = "PUBLISHED_TASKS_TABLE_MISSING"
REASON_QUERY_FAILED = "QUERY_FAILED"
REASON_SESSION_UNAVAILABLE = "SESSION_FACTORY_UNAVAILABLE"
REASON_EXPLICIT_UNAVAILABLE = "EXPLICITLY_UNAVAILABLE"


class PublishRegistryUnavailable(RuntimeError):
    """注册表不可用的内部信号（仅用于实现内部，不向上抛到业务层）。

    业务层契约是「返回 None 表示无法确定」，而不是抛异常：这样调用方
    （library_service）可以用统一分支处理，且不会因为一个可选依赖
    不可用而让整个问答 500。本异常只在**实现内部**用于把
    "为什么不可用" 携带到 describe()/last_error 上。
    """

    def __init__(self, reason: str, detail: Optional[str] = None) -> None:
        super().__init__((reason + (": " + detail if detail else "")))
        self.reason = reason
        self.detail = detail


class BasePublishRegistry:
    """只读发布注册表接口（三个实现共享的契约与诊断面）。

    子类必须实现 _lookup(task_version_id) -> Optional[FrozenSet[str]]，
    并抛出 PublishRegistryUnavailable 表达"无法确定"。
    published_classes() 负责把内部信号统一翻译成 None，并记录诊断信息。
    """

    #: 实现名（诊断面用，冻结字符串）。
    kind = "base"

    def __init__(self) -> None:
        # 最近一次查询的诊断信息（只读观测面，不参与放行判断）。
        self.last_error: Optional[str] = None
        self.last_reason: Optional[str] = None
        self.last_status: str = REGISTRY_AVAILABLE
        self.query_count: int = 0

    # ---------------- 子类实现 ----------------
    def _lookup(self, task_version_id: str) -> Optional[FrozenSet[str]]:
        raise NotImplementedError

    # ---------------- 统一入口 ----------------
    def published_classes(self, task_version_id: Any) -> Optional[FrozenSet[str]]:
        """返回该 task_version 已发布的班级集合；None = 无法确定（必须拒绝）。

        语义（三个实现必须一致）：
          * frozenset({...}) -> 已发布给这些班
          * frozenset()      -> 确定未发布
          * None             -> 无法确定（fail closed）
        """
        tv = str(task_version_id or "").strip()
        self.query_count += 1
        if not tv:
            # 没有版本号不是"未发布"，而是"问错了" -> 无法确定（保守方向）。
            self._mark_unavailable(REASON_NO_TASK_VERSION)
            return None
        try:
            result = self._lookup(tv)
        except PublishRegistryUnavailable as exc:
            self._mark_unavailable(exc.reason, exc.detail)
            return None
        except Exception as exc:  # noqa: BLE001 - 任何意外都不得放行
            # 兜底：未预期的异常绝不能变成"放行"，也不能让问答 500。
            self._mark_unavailable(REASON_QUERY_FAILED, repr(exc))
            return None
        self.last_error = None
        self.last_reason = None
        self.last_status = REGISTRY_AVAILABLE
        return result

    def _mark_unavailable(self, reason: str, detail: Optional[str] = None) -> None:
        self.last_status = REGISTRY_UNAVAILABLE
        self.last_reason = reason
        self.last_error = (reason + (": " + detail if detail else ""))

    # ---------------- 诊断面 ----------------
    def available(self) -> bool:
        """最近一次查询是否拿到了确定答案（不是"配置是否存在"）。"""
        return self.last_status == REGISTRY_AVAILABLE

    def describe(self) -> dict:
        """可安全输出的诊断信息（不含任何凭据/连接串口令）。"""
        return {
            "registry_kind": self.kind,
            "status": self.last_status,
            "reason": self.last_reason,
            "query_count": self.query_count,
        }


# --------------------------------------------------------------------------- #
# 1) 核心库实现（生产权威源）
# --------------------------------------------------------------------------- #
class CoreSessionPublishRegistry(BasePublishRegistry):
    """从**核心库**读发布记录（SQLAlchemy session_factory）—— 生产权威源。

    为什么用 session_factory 而不是裸 DSN：
      核心库可能是 SQLite 也可能是 PostgreSQL（src/persistence/target.py
      的 core_url() 由 V2_PG_CORE_DSN 决定）。session_factory 让本类
      **不需要知道后端是什么**，也就不会出现"生产切了 PG，注册表还在
      拼 sqlite 路径"这类分裂。backend_of() 仍可用于诊断。

    为什么每次查询开新 session 并立即关闭：
      注册表可能在请求线程里被调用，长生命周期 session 会跨线程共享连接。
      每次开/关最简单也最安全（发布查询是低频、单行主键查询）。

    草稿隔离（安全关键）：
      只认 status == 'published'。D-01 的 create_task() 会写 status='draft'
      且 task_version_id 为占位值 TV-DRAFT-<task_id>；若不过滤 status，
      教师刚创建的草稿就会被当成"已发布"从而让学生检索到内容。
      status 为 None 视为 published（历史行语义，与 repository 口径一致）。
    """

    kind = "core_session"

    def __init__(self, session_factory: Any, *, backend: Optional[str] = None) -> None:
        super().__init__()
        self.session_factory = session_factory
        self.backend = backend

    def _lookup(self, task_version_id: str) -> Optional[FrozenSet[str]]:
        if self.session_factory is None:
            raise PublishRegistryUnavailable(REASON_SESSION_UNAVAILABLE)
        try:
            from src.persistence.models import PublishedTaskRow
        except Exception as exc:  # noqa: BLE001
            raise PublishRegistryUnavailable(REASON_DRIVER_MISSING, repr(exc))
        session = None
        try:
            session = self.session_factory()
            rows = (session.query(PublishedTaskRow.class_id, PublishedTaskRow.status)
                    .filter(PublishedTaskRow.task_version_id == str(task_version_id))
                    .all())
        except Exception as exc:  # noqa: BLE001 - 表不存在/连接失败都是"无法确定"
            raise PublishRegistryUnavailable(REASON_QUERY_FAILED, repr(exc))
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:  # noqa: BLE001 - 关闭失败不得影响结论
                    pass
        # ---- 草稿隔离：只认 published（None 视为 published）----
        classes = set()
        for class_id, status in rows:
            if (status or STATUS_PUBLISHED) != STATUS_PUBLISHED:
                continue
            if class_id:
                classes.add(str(class_id))
        return frozenset(classes)

    def describe(self) -> dict:
        d = super().describe()
        d["backend"] = self.backend
        return d


# --------------------------------------------------------------------------- #
# 2) 资产库实现（兼容既有测试与合成环境）
# --------------------------------------------------------------------------- #
class AssetSqlitePublishRegistry(BasePublishRegistry):
    """从**资产库 sqlite**（assets/real/library.db）读发布记录。

    这是 L1 修复前的**唯一**实现，保留它是为了：
      * 既有测试（tests/unit/_publish_fixture.py 在迷你库里建 published_tasks）
        继续按原样工作，不必重写；
      * 合成/离线环境的兼容路径。

    ★ 但它**不是**生产权威源。生产装配必须注入 CoreSessionPublishRegistry。
      本类保留用于"资产库自身带发布表"的兼容场景，不是回退放行通道。

    status 列的兼容性：
      资产库的真实表是**旧 8 列 schema**（实测无 status 列），而测试
      fixture 建的表同样无 status 列。所以本类**按列存在性**决定是否过滤：
        * 有 status 列 -> 只认 published（与核心库口径一致）
        * 无 status 列 -> 不加过滤（历史行语义：出现在表里即已发布）
      绝不因为"没有 status 列"就拒绝所有行 —— 那会把既有兼容路径打死。
    """

    kind = "asset_sqlite"

    def __init__(self, db_path: Optional[str]) -> None:
        super().__init__()
        self.db_path = db_path
        self._status_column: Optional[bool] = None  # None = 尚未探测

    def _has_status_column(self, con: sqlite3.Connection) -> bool:
        if self._status_column is None:
            try:
                cols = [r[1] for r in con.execute("pragma table_info(published_tasks)")]
            except sqlite3.Error:
                cols = []
            self._status_column = "status" in cols
        return bool(self._status_column)

    def _lookup(self, task_version_id: str) -> Optional[FrozenSet[str]]:
        if not self.db_path:
            raise PublishRegistryUnavailable(REASON_NO_DATASOURCE)
        if not os.path.exists(self.db_path):
            raise PublishRegistryUnavailable(REASON_FILE_NOT_FOUND, str(self.db_path))
        try:
            con = sqlite3.connect("file:" + str(self.db_path) + "?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise PublishRegistryUnavailable(REASON_OPEN_FAILED, repr(exc))
        try:
            try:
                has_status = self._has_status_column(con)
                if has_status:
                    rows = con.execute(
                        "select class_id, status from published_tasks"
                        " where task_version_id=?", (task_version_id,)).fetchall()
                else:
                    rows = [(r[0], None) for r in con.execute(
                        "select class_id from published_tasks where task_version_id=?",
                        (task_version_id,)).fetchall()]
            except sqlite3.Error as exc:
                # 表不存在（旧库 / 迷你库）同样是"无法确定" -> 下游拒绝。
                raise PublishRegistryUnavailable(REASON_TABLE_MISSING, repr(exc))
        finally:
            con.close()
        classes = set()
        for class_id, status in rows:
            if (status or STATUS_PUBLISHED) != STATUS_PUBLISHED:
                continue
            if class_id:
                classes.add(str(class_id))
        return frozenset(classes)

    def describe(self) -> dict:
        d = super().describe()
        # 只回显路径本身（本地文件路径不含凭据）；不回显任何连接口令。
        d["db_path"] = self.db_path
        return d


# --------------------------------------------------------------------------- #
# 3) 不可用实现（装配失败时的显式 fail-closed 占位）
# --------------------------------------------------------------------------- #
class UnavailablePublishRegistry(BasePublishRegistry):
    """显式"不可用"注册表：任何查询都返回 None（fail closed）且可诊断。

    为什么需要它而不是"传 None 给 CoreSessionPublishRegistry"：
      显式对象让装配层能**如实声明**"这次部署没有发布数据源"，而不是
      让 None 悄悄流进业务层变成 AttributeError 或被误当成"未发布"。
      诊断面上 REGISTRY_UNAVAILABLE + 原因码清晰可读，运维一眼能定位。
    """

    kind = "unavailable"

    def __init__(self, reason: str = REASON_EXPLICIT_UNAVAILABLE,
                 detail: Optional[str] = None) -> None:
        super().__init__()
        self._reason = reason
        self._detail = detail

    def _lookup(self, task_version_id: str) -> Optional[FrozenSet[str]]:
        raise PublishRegistryUnavailable(self._reason, self._detail)


# --------------------------------------------------------------------------- #
# 装配辅助：把"可选的核心库 session_factory"翻译成注册表
# --------------------------------------------------------------------------- #
def backend_of_factory(session_factory: Any) -> Optional[str]:
    """探测 session_factory 绑定的后端（'sqlite' / 'postgresql'），仅用于诊断。

    复用 src/persistence/target.py 的 backend_of()：它读的是**活引擎**的
    真实 URL（ground truth），而不是环境变量 —— 测试可能在 V2_PG_CORE_DSN
    已设置的情况下开一个临时 SQLite，此时环境变量会说谎、活引擎不会。

    任何探测失败都返回 None（诊断字段缺失，不影响任何放行判断）。
    """
    if session_factory is None:
        return None
    try:
        from src.persistence.target import backend_of
    except Exception:  # noqa: BLE001 - 诊断辅助不可用不得影响装配
        return None
    probe_session = None
    try:
        probe_session = session_factory()
        return backend_of(probe_session)
    except Exception:  # noqa: BLE001
        return None
    finally:
        if probe_session is not None:
            try:
                probe_session.close()
            except Exception:  # noqa: BLE001
                pass


def build_publish_registry(session_factory: Any = None,
                           *, db_path: Optional[str] = None,
                           prefer: str = "core") -> BasePublishRegistry:
    """按可用性选择注册表实现（**装配层唯一入口**）。

    优先级（prefer="core"，生产默认）：
      1. 传了 session_factory -> CoreSessionPublishRegistry（生产权威源）
      2. 否则传了 db_path    -> AssetSqlitePublishRegistry（兼容/合成环境）
      3. 都没有              -> UnavailablePublishRegistry（fail closed）

    prefer="asset" 强制走资产库实现（既有测试与合成环境的显式选择）。

    为什么把选择逻辑收敛在这里：
      生产（app.py）和测试需要不同数据源，但业务层不该写 if 判断。
      一个纯函数决定实现，装配层显式调用，业务层只依赖接口。
    """
    if prefer == "asset":
        return AssetSqlitePublishRegistry(db_path)
    if session_factory is not None:
        return CoreSessionPublishRegistry(session_factory)
    if db_path:
        return AssetSqlitePublishRegistry(db_path)
    return UnavailablePublishRegistry(REASON_NO_DATASOURCE)


__all__ = [
    "STATUS_PUBLISHED",
    "REGISTRY_AVAILABLE",
    "REGISTRY_UNAVAILABLE",
    "REASON_NO_TASK_VERSION",
    "REASON_NO_DATASOURCE",
    "REASON_DRIVER_MISSING",
    "REASON_FILE_NOT_FOUND",
    "REASON_OPEN_FAILED",
    "REASON_TABLE_MISSING",
    "REASON_QUERY_FAILED",
    "REASON_SESSION_UNAVAILABLE",
    "REASON_EXPLICIT_UNAVAILABLE",
    "PublishRegistryUnavailable",
    "BasePublishRegistry",
    "CoreSessionPublishRegistry",
    "AssetSqlitePublishRegistry",
    "UnavailablePublishRegistry",
    "backend_of_factory",
    "build_publish_registry",
]
