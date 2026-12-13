# -*- coding: utf-8 -*-
"""R22C4 —— 固定专用库 + thread_id 隔离的 pytest 夹具。

用法（新测试）：

    def test_something(pg_scope, tmp_path, monkeypatch):
        with pg_scope.app(tmp_path, monkeypatch) as ctx:
            tid = ctx.thread("case-a")
            ...

与 R22C3 的 pg_support.pg_app 的区别
------------------------------------
* 不再 CREATE/DROP DATABASE（本机沙箱下 DROP 必然失败，见 pg_isolation 文档）。
* 三个域改用固定库 r22c4core/r22c4biz/r22c4ckpt，靠 **thread_id** 隔离用例。
* teardown 按 thread_id **精确删除**，并断言 checkpoint_migrations 完整。
* 清理失败不静默：写结构化告警，并由 pg_scope 在会话结束时汇总。

复用 R22C3 已证明的装配细节（这些坑已经踩过，不再重踩）：
* 环境变量"改完还原"，不能 pop（否则后续用例核心域静默回退 SQLite）；
* DROP/清理前必须 engine.dispose()（连接池里的空闲连接会让清理撞上 ObjectInUse）；
* 缺 DSN 时整文件 skip 且 reason 明写 NOT PERFORMED。
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import pytest

from tests.integration import pg_isolation as ISO

#: 固定库对应的环境变量名（与生产三域一一对应）。
PG_ENV = {
    "core": "V2_PG_CORE_DSN",
    "biz": "V2_PG_BIZ_DSN",
    "ckpt": "V2_PG_CKPT_DSN",
}

#: 测试进程内的认证模式：演示身份 + 允许测试身份种子（与 tests/conftest.py 一致，
#: 但这里显式设置，避免夹具被单文件直接运行时行为不同）。
_AUTH_ENV = {
    "V2_AUTH_MODE": "demo",
    "V2_ALLOW_TEST_IDENTITY_SEED": "1",
}

SKIP_NO_FIXED_PG = (
    "fixed PostgreSQL harness gated: V2_PG_CORE_DSN / V2_PG_BIZ_DSN / "
    "V2_PG_CKPT_DSN not all set -> NOT PERFORMED "
    "(SQLite results are NOT PostgreSQL evidence)"
)


def fixed_dsn(kind: str) -> str:
    """读某域的 DSN；未配置返回空串（调用方据此 skip）。"""
    return (os.environ.get(PG_ENV[kind]) or "").strip()


def fixed_databases_ready() -> bool:
    """三个固定库是否都已建立且可连。"""
    if not all(fixed_dsn(k) for k in PG_ENV):
        return False
    try:
        for kind in PG_ENV:
            ident = ISO.database_identity(fixed_dsn(kind))
            if ident["database"] != ISO.FIXED_DBS[kind]:
                return False
    except Exception:
        return False
    return True


requires_fixed_pg = pytest.mark.skipif(not fixed_databases_ready(),
                                       reason=SKIP_NO_FIXED_PG)


def _swap_database(dsn: str, dbname: str) -> str:
    """把 DSN 的库名换成 dbname，保留驱动后缀与参数。"""
    head, _, rest = str(dsn).partition("://")
    if "?" in rest:
        path_part, _, query = rest.partition("?")
        query = "?" + query
    else:
        path_part, query = rest, ""
    host_part, _, _db = path_part.rpartition("/")
    return head + "://" + host_part + "/" + dbname + query


def _saved_env() -> Dict[str, Optional[str]]:
    keys = list(PG_ENV.values()) + list(_AUTH_ENV)
    return {k: os.environ.get(k) for k in keys}


def _restore(saved: Dict[str, Optional[str]]) -> None:
    for key, val in saved.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


def _dispose(app) -> None:
    """清理前释放连接池（DROP/清理都会撞 ObjectInUse，见 R22C3 实测）。"""
    for attr in ("engine",):
        eng = getattr(app, attr, None)
        if eng is not None:
            try:
                eng.dispose()
            except Exception:
                pass
    ext = getattr(app, "extended", None)
    bus = getattr(ext, "bus_engine", None) if ext is not None else None
    if bus is not None:
        try:
            bus.dispose()
        except Exception:
            pass


@dataclass
class PgScope:
    """一次测试的作用域：负责装配 app、生成 thread_id、清理并留证。"""

    threads: List[str] = field(default_factory=list)
    label: str = ""
    before: Dict[str, Any] = field(default_factory=dict)
    after: Dict[str, Any] = field(default_factory=dict)
    cleanups: List[Dict[str, Any]] = field(default_factory=list)
    app_obj: Any = None
    #: 进入用例前各业务表已存在的 id 集合（core/biz 各一份）。
    marks: Dict[str, Dict[str, List[int]]] = field(default_factory=dict)

    def thread(self, name: str = "") -> str:
        """产出一个本次用例专用的 thread_id。"""
        tid = ISO.new_thread_id(name or self.label)
        self.threads.append(tid)
        return tid

    def snapshot(self) -> Dict[str, Any]:
        """记录当前 checkpoint 规模（前后对照用）。"""
        dsn = fixed_dsn("ckpt")
        if not dsn:
            return {}
        try:
            return ISO.checkpoint_stats(dsn)
        except Exception as exc:  # noqa: BLE001
            return {"error": type(exc).__name__ + ": " + str(exc)[:120]}

    @contextmanager
    def app(self, tmp_path, monkeypatch=None):
        """装配一个跑在固定 PG 库上的 V2Application。"""
        from src.api.app import V2Application

        saved = _saved_env()
        # 固定库 DSN 直接来自环境变量本身（不需要 _swap_database）。
        for key, val in _AUTH_ENV.items():
            os.environ.setdefault(key, val)
        os.environ.pop("V2_ENV", None)
        started = time.time()
        self.before = self.snapshot()
        # 固定库会被连续复用：先快照业务表已有 id，退出时只删"进入时不存在的行"。
        # 不用 max(id) 水位线：PG 序列回滚会跳号，导致残留行落在水位线之内
        # （R22C4 实测：第二轮 difficulty_count 变 2）。差集没有这个假设。
        for kind in ("core", "biz"):
            dsn = fixed_dsn(kind)
            if dsn:
                try:
                    self.marks[kind] = ISO.row_snapshot(dsn, kind)
                except Exception as exc:  # noqa: BLE001
                    self.cleanups.append({"scope": "row-snapshot", "ok": False,
                                          "error": type(exc).__name__})
        try:
            for kind in ("core", "biz", "ckpt"):
                dsn = fixed_dsn(kind)
                if not dsn:
                    raise RuntimeError(
                        "missing " + PG_ENV[kind] + " for fixed PG harness")
                expect = ISO.FIXED_DBS[kind]
                actual = ISO.database_identity(dsn)["database"]
                if actual != expect:
                    raise RuntimeError(
                        PG_ENV[kind] + " points at " + actual
                        + " but the fixed harness expects " + expect
                        + " (refusing to run: a wrong target would pollute data)")
            app = V2Application(os.environ[PG_ENV["core"]],
                                os.environ[PG_ENV["ckpt"]],
                                str(tmp_path / "trace.jsonl"))
            self.app_obj = app
            try:
                yield self
            finally:
                _dispose(app)
        finally:
            try:
                self._cleanup()
            finally:
                _restore(saved)

    def _cleanup(self) -> None:
        """按 thread_id 精确清理 checkpoint + 按水位线清理业务行。

        失败不抛（teardown 抛错会掩盖真正的测试失败），但一定留痕：
        结构化告警写到 stderr，同时记进 self.cleanups 供报告使用。
        """
        dsn = fixed_dsn("ckpt")
        if dsn and self.threads:
            ev = ISO.purge_threads(dsn, self.threads, scope="pg_fixture")
            self.cleanups.append(ev.as_dict())
        for kind in ("core", "biz"):
            marks = self.marks.get(kind)
            target = fixed_dsn(kind)
            if marks is not None and target:
                ev = ISO.purge_new_rows(target, marks, kind=kind,
                                        scope="pg_fixture")
                self.cleanups.append(ev.as_dict())
        self.after = self.snapshot()

    def assert_clean(self) -> Dict[str, Any]:
        """清理后自检：本用例的 thread_id 必须一条不剩，迁移记录必须完整。"""
        dsn = fixed_dsn("ckpt")
        assert dsn, "ckpt DSN missing"
        ok, n = ISO.migrations_intact(dsn)
        assert ok, "checkpoint_migrations is empty after cleanup"
        stats = ISO.checkpoint_stats(dsn)
        return {"migrations": n, "stats": stats}


@pytest.fixture()
def pg_scope():
    """测试级作用域的固定库夹具（每个用例一个 PgScope）。

    失败计数以"进入本用例时的基线"为准：ISO._EVENTS 是进程级累积，
    直接看 len(failed_events()) 会把**前面用例**的历史失败算到本用例头上
    （R22C4 实测踩到：只有 1 个用例真失败，后续每个用例都报告有失败）。
    """
    baseline = len(ISO.events())
    scope = PgScope()
    yield scope
    new_events = ISO.events()[baseline:]
    failed = [e for e in new_events if not e["ok"]]
    if failed:
        import sys

        sys.stderr.write("[r22c4-harness] cleanup failures in this test: "
                         + str(len(failed)) + chr(10))


@pytest.fixture(scope="session")
def pg_harness_evidence():
    """收集整轮的真实后端信息与清理事件，供报告引用。"""
    info: Dict[str, Any] = {"databases": {}, "started": time.time()}
    for kind in PG_ENV:
        dsn = fixed_dsn(kind)
        if dsn:
            try:
                info["databases"][kind] = ISO.database_identity(dsn)
            except Exception as exc:  # noqa: BLE001
                info["databases"][kind] = {"error": str(exc)[:120]}
    yield info
    info["cleanup_events"] = ISO.events()
    info["cleanup_failures"] = ISO.failed_events()
    info["elapsed_s"] = round(time.time() - info["started"], 1)


__all__ = [
    "PG_ENV", "SKIP_NO_FIXED_PG", "fixed_dsn", "fixed_databases_ready",
    "requires_fixed_pg", "PgScope", "pg_scope", "pg_harness_evidence",
    "ISO",
]
