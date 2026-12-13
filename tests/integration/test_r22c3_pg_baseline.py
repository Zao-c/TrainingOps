# -*- coding: utf-8 -*-
"""V2-R22C3 / A3 —— 真实 PostgreSQL 上的重构前行为基线。

这个文件回答一个问题：**R22C1 的安全规则与既有业务契约，在真实 PostgreSQL +
PostgresSaver 上是否同样成立？**

为什么必须在 PG 上重跑而不是相信 SQLite 的绿
-------------------------------------------
    * SQLite 的 CHECK/UNIQUE 约束、事务隔离、类型强制都与 PG 不同；
    * SqliteSaver 与 PostgresSaver 的序列化路径不同，
      checkpoint 里 pending_proposal 的往返形状未必一致；
    * PK 唯一性在并发下的表现不同（SQLite 是库级写锁）。

    所以"SQLite 全绿"只能证明逻辑正确，不能证明**存储层**正确。

覆盖任务书 §A3 的十项：
    1 Agent interrupt   2 CONFIRM   3 CANCEL   4 MODIFY
    5 服务重启后恢复   6 跨用户 thread_id 操作
    7 旧 anomaly checkpoint 合法恢复
    8 旧 difficulty checkpoint 业务校验
    9 operation_id 幂等写入   10 core/business 双库事务与失败处理

诚实声明：需要 V2_PG_* 三个 DSN 才运行；缺任何一个就整文件 skip 且写明
NOT PERFORMED，绝不静默退化成 SQLite 运行。
"""
from __future__ import annotations

import os
import sys
import threading
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from tests.integration.pg_support import (
    assert_real_postgres, has_real_postgres, pg_app, pg_app_on, pg_dsn,
    pg_schemas, requires_pg, SKIP_NO_DSN,
)

pytestmark = [pytest.mark.integration, requires_pg]

SA = {"X-Session-Token": "demo-student-a"}   # U-SYN-A / C1-SYN / TR-SYN-A
SB = {"X-Session-Token": "demo-student-b"}   # U-SYN-B / C2-SYN / TR-SYN-B

DIFFICULTY_MSG = "记录难点：我不会示教器按键功能"
ANOMALY_MSG = "设备冒烟了，需要上报异常"


@contextmanager
def _running(app):
    import httpx  # noqa: F401  (imported here so a missing dep fails loudly)
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield "http://127.0.0.1:" + str(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


def _turn(base, headers, body):
    import httpx
    with httpx.Client(base_url=base, timeout=60.0) as c:
        r = c.post("/api/agent/turn", headers=headers, json=body)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {}


def _start(base, headers, tid, message=DIFFICULTY_MSG):
    return _turn(base, headers, {"mode": "start", "thread_id": tid,
                                 "message": message})


def _resume(base, headers, tid, action):
    return _turn(base, headers, {"mode": "resume", "thread_id": tid,
                                 "confirm_action": action})


# --------------------------------------------------------------------------- #
# 0. 后端证明：先证明，再谈结论
# --------------------------------------------------------------------------- #
def test_pg00_backend_is_really_postgres(pg_evidence):
    """**最关键的一条**：确认这次运行真的连到了 PostgreSQL。

    "我配了 DSN" 不等于 "我真的连到了 PG"。只有查询能区分。
    """
    from src.persistence import make_engine

    info = assert_real_postgres(make_engine(pg_dsn("core")), label="core")
    assert info["version"].lower().startswith("postgresql")
    assert info["database"]
    pg_evidence["core"] = info

    info_b = assert_real_postgres(make_engine(pg_dsn("biz")), label="biz")
    pg_evidence["biz"] = info_b

    info_c = assert_real_postgres(make_engine(pg_dsn("ckpt")), label="ckpt")
    pg_evidence["ckpt"] = info_c

    # 三个库必须是不同的数据库（隔离性）
    dbs = {info["database"], info_b["database"], info_c["database"]}
    assert len(dbs) == 3, "core/biz/ckpt 必须落在三个独立数据库: " + repr(dbs)


def test_pg01_checkpointer_is_postgres_saver():
    """checkpoint 后端必须是 PostgresSaver，而不是 SqliteSaver。"""
    from src.agent.checkpointer import is_postgres_ref, make_checkpointer

    dsn = pg_dsn("ckpt")
    assert is_postgres_ref(dsn) is True
    with make_checkpointer(dsn) as saver:
        cls = type(saver).__name__
        assert "Postgres" in cls, "expected PostgresSaver, got " + cls


# --------------------------------------------------------------------------- #
# 1~4. interrupt / CONFIRM / CANCEL / MODIFY
# --------------------------------------------------------------------------- #
def test_pg02_interrupt_then_confirm_writes_once(tmp_path):
    """Agent interrupt -> CONFIRM -> 单次写入，且业务行真的进了 PG。"""
    from src.persistence import TrainingRepository

    with pg_app(tmp_path) as app:
        assert_real_postgres(app.engine, label="app.core")
        with _running(app) as base:
            tid = "PG-T-CONFIRM"
            st, b = _start(base, SA, tid)
            assert st == 200 and b["ok"] is True
            assert b["intent"] == "REQUEST_DIFFICULTY"
            assert "human_confirm" in (b.get("next") or [])
            assert b["difficulty_count"] == 0

            st2, b2 = _resume(base, SA, tid, "CONFIRM")
            assert st2 == 200 and b2["ok"] is True
            assert b2["created"] is True
            assert b2["difficulty_count"] == 1
            assert b2["error_code"] is None

        # 直接查库确认（不只看 HTTP 回包）
        assert TrainingRepository(app.Session).count_difficulties() == 1


def test_pg03_cancel_writes_nothing(tmp_path):
    """CANCEL 不写业务行（F01）。"""
    from src.persistence import TrainingRepository

    with pg_app(tmp_path) as app:
        with _running(app) as base:
            tid = "PG-T-CANCEL"
            _start(base, SA, tid)
            st, b = _resume(base, SA, tid, "CANCEL")
            assert st == 200 and b["ok"] is True
            assert b["difficulty_count"] == 0
        assert TrainingRepository(app.Session).count_difficulties() == 0


def test_pg04_modify_does_not_write(tmp_path):
    """MODIFY 走 recompose，不产生业务行。"""
    from src.persistence import TrainingRepository

    with pg_app(tmp_path) as app:
        with _running(app) as base:
            tid = "PG-T-MODIFY"
            _start(base, SA, tid)
            st, b = _resume(base, SA, tid, "MODIFY")
            assert st == 200
            assert b.get("difficulty_count", 0) == 0
        assert TrainingRepository(app.Session).count_difficulties() == 0


# --------------------------------------------------------------------------- #
# 5. 服务重启后恢复（新进程/新实例，同一个 PG）
# --------------------------------------------------------------------------- #
def test_pg05_restart_recovery_same_pg(tmp_path):
    """重建 V2Application（模拟重启）后，仍能从 PG checkpoint 恢复。"""
    from src.persistence import TrainingRepository

    # 同一批 schema 上重建实例才叫"重启"；换 schema 那是换了环境
    with pg_schemas() as schemas:
        with pg_app_on(tmp_path, schemas, trace_name="trace1.jsonl") as app:
            with _running(app) as base:
                tid = "PG-T-RESTART"
                st, b = _start(base, SA, tid)
                assert st == 200 and b["ok"] is True

        app2 = None
        with pg_app_on(tmp_path, schemas, trace_name="trace2.jsonl") as app2:
            with _running(app2) as base2:
                st_b, b_b = _resume(base2, SB, tid, "CONFIRM")
                assert b_b.get("ok") is False, "跨用户恢复必须被拒"
                st_a, b_a = _resume(base2, SA, tid, "CONFIRM")
                assert st_a == 200 and b_a["ok"] is True
                assert b_a["created"] is True
        assert TrainingRepository(app2.Session).count_difficulties() == 1


# --------------------------------------------------------------------------- #
# 6. 跨用户 thread_id 操作（R22C1 安全规则）
# --------------------------------------------------------------------------- #
def test_pg06_cross_user_confirm_and_cancel_rejected(tmp_path):
    """B 用 A 的 thread_id：CONFIRM/CANCEL/MODIFY 一律拒绝，且零影响。"""
    from src.persistence import TrainingRepository

    with pg_app(tmp_path) as app:
        with _running(app) as base:
            tid = "PG-T-XUSER"
            _start(base, SA, tid)
            for action in ("CANCEL", "CONFIRM", "MODIFY"):
                st, b = _resume(base, SB, tid, action)
                assert st in (200, 403), action + " unexpected status " + str(st)
                assert b.get("ok") is False, action + " must be rejected"
                assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
            # 零影响：所有者仍能完成
            st_a, b_a = _resume(base, SA, tid, "CONFIRM")
            assert st_a == 200 and b_a["ok"] is True
            assert b_a["created"] is True
        assert TrainingRepository(app.Session).count_difficulties() == 1


# --------------------------------------------------------------------------- #
# 7~8. 旧 checkpoint 的安全拒绝与合法恢复
# --------------------------------------------------------------------------- #
def _strip_owner(app, tid):
    """把真实 PG checkpoint 改写成旧格式（去掉 owner_user_id）。"""
    from src.agent.checkpointer import make_checkpointer
    from src.agent.graph import build_graph
    from src.contracts import TrustedContext

    ctx = TrustedContext.from_session("U-SYN-A", "student", "T-SYN",
                                      ["C1-SYN"], "TR", "RQ")
    with make_checkpointer(app.ckpt_path) as cp:
        g = build_graph(app._runtime(ctx), checkpointer=cp)
        cfg = {"configurable": {"thread_id": tid}}
        prop = dict((g.get_state(cfg).values or {}).get("pending_proposal") or {})
        prop.pop("owner_user_id", None)
        g.update_state(cfg, {"pending_proposal": prop})
        return dict((g.get_state(cfg).values or {}).get("pending_proposal") or {})


def test_pg07_legacy_anomaly_with_provable_owner_recovers(tmp_path):
    """旧 anomaly 提案（无 owner）在 PG 上仍能按 training_runs 证明归属并恢复。"""
    with pg_app(tmp_path) as app:
        with _running(app) as base:
            tid = "PG-T-LEGACY-ANOMALY"
            _start(base, SA, tid, message=ANOMALY_MSG)
            prop = _strip_owner(app, tid)
            assert "owner_user_id" not in prop

            st_a, b_a = _resume(base, SA, tid, "CONFIRM")
            assert st_a == 200 and b_a["ok"] is True
            assert b_a["anomaly_report_count"] == 1


def test_pg08_legacy_difficulty_needs_owner_field(tmp_path):
    """旧 difficulty 提案：归属可证明但结构不完整 -> 确定失败（不是 500）。"""
    with pg_app(tmp_path) as app:
        with _running(app) as base:
            tid = "PG-T-LEGACY-DIFF"
            _start(base, SA, tid)
            _strip_owner(app, tid)

            st, b = _resume(base, SA, tid, "CONFIRM")
            assert st == 400, (
                "should be a business validation failure, got " + str(st)
                + " body=" + str(b)[:400])


# --------------------------------------------------------------------------- #
# 9. operation_id 幂等写入
# --------------------------------------------------------------------------- #
def test_pg09_repeat_confirm_is_idempotent(tmp_path):
    """重复 CONFIRM 只产生一行（operation_id UNIQUE 在 PG 上生效）。"""
    from src.persistence import TrainingRepository

    with pg_app(tmp_path) as app:
        with _running(app) as base:
            tid = "PG-T-IDEMPOTENT"
            _start(base, SA, tid)
            _s1, b1 = _resume(base, SA, tid, "CONFIRM")
            assert b1["created"] is True
            _s2, b2 = _resume(base, SA, tid, "CONFIRM")
            assert b2["difficulty_count"] == 1, "duplicate CONFIRM wrote twice"
        assert TrainingRepository(app.Session).count_difficulties() == 1
        assert TrainingRepository(app.Session).count_audits() == 1


# --------------------------------------------------------------------------- #
# 10. 双库事务边界
# --------------------------------------------------------------------------- #
def test_pg10_core_and_business_databases_stay_separate(tmp_path):
    """core 与 business 必须落在不同库、不同 schema，表不互相可见。"""
    from sqlalchemy import text

    with pg_app(tmp_path) as app:
        core_info = assert_real_postgres(app.engine, label="core")
        biz_info = assert_real_postgres(app.extended.bus_engine, label="biz")

        assert core_info["database"] != biz_info["database"], \
            "core 与 business 必须分库"

        def _tables(engine):
            with engine.connect() as c:
                rows = c.execute(text(
                    "select table_name from information_schema.tables "
                    "where table_schema = current_schema()")).scalars().all()
            return set(rows)

        core_tables = _tables(app.engine)
        biz_tables = _tables(app.extended.bus_engine)

        # 核心域关键表在 core，业务域关键表在 biz
        assert "training_runs" in core_tables
        assert "difficulty_records" in core_tables
        assert "anomaly_reports" in biz_tables

        # 关键：核心表不得出现在业务库（证明 Base 隔离生效）
        assert "training_runs" not in biz_tables, \
            "core 表出现在了业务库：DeclarativeBase 隔离被破坏"
        assert "anomaly_reports" not in core_tables, \
            "business 表出现在了核心库：DeclarativeBase 隔离被破坏"


def test_pg11_anomaly_writes_to_business_db_only(tmp_path):
    """anomaly 落业务库，且不影响核心库的困难记录计数。"""
    from src.persistence import TrainingRepository

    with pg_app(tmp_path) as app:
        with _running(app) as base:
            tid = "PG-T-ANOMALY-WRITE"
            _start(base, SA, tid, message=ANOMALY_MSG)
            st, b = _resume(base, SA, tid, "CONFIRM")
            assert st == 200 and b["ok"] is True
            assert b["anomaly_report_count"] == 1
            # 困难记录不应因此增加
            assert b["difficulty_count"] == 0
        assert TrainingRepository(app.Session).count_difficulties() == 0

