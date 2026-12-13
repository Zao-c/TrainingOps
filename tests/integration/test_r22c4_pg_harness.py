# -*- coding: utf-8 -*-
"""R22C4 / B —— 固定专用库测试环境的隔离、清理与可复用性验证。

这个文件回答的是"测试环境本身可信吗"，不是业务功能对不对：

    * 两个用例在同一批固定库上跑，状态会不会互相污染？
    * 清理是不是真的按 thread_id 精确删，而不是"看起来删了"？
    * checkpoint_migrations 会不会被误删（saver 之后就用不了了）？
    * 清理闸门会不会在误连生产库时拒绝而不是静默执行？

诚实声明：需要三个 V2_PG_*_DSN 且指向固定库 r22c4core/r22c4biz/r22c4ckpt；
缺一则整文件 skip 并写明 NOT PERFORMED。SQLite 的绿不能替代这里的证据。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from tests.integration import pg_isolation as ISO
from tests.integration.pg_fixed import (
    PG_ENV, fixed_dsn, requires_fixed_pg, SKIP_NO_FIXED_PG, pg_scope,
    pg_harness_evidence,
)

pytestmark = [pytest.mark.integration, requires_fixed_pg]

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
DIFFICULTY_MSG = "记录难点：我不会示教器按键功能"


def _start(app, thread_id, headers=SA, message=DIFFICULTY_MSG):
    """直接走应用层入口，避免端口/线程带来的不确定性。"""
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext

    token = headers["X-Session-Token"]
    info = DEMO_SESSIONS[token]
    ctx = TrustedContext.from_session(info["user_id"], info["role"], "TENANT-SYN",
                                      info["class_scope_ids"], "t-" + thread_id,
                                      "r-" + thread_id)
    return app._agent_turn(ctx, {"mode": "start", "thread_id": thread_id,
                                 "message": message})


def _resume(app, thread_id, action, headers=SA):
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext

    info = DEMO_SESSIONS[headers["X-Session-Token"]]
    ctx = TrustedContext.from_session(info["user_id"], info["role"], "TENANT-SYN",
                                      info["class_scope_ids"], "t-r-" + thread_id,
                                      "r-r-" + thread_id)
    return app._agent_turn(ctx, {"mode": "resume", "thread_id": thread_id,
                                 "confirm_action": action})


def _body(result):
    """_agent_turn 返回 (status, headers, body_bytes)；统一解成 (status, dict)。

    R22C3 的测试走 HTTP（httpx 自动解 JSON），本文件直接调应用层，
    拿到的是原始三元组，因此这里必须显式解码，不能想当然按二元组处理。
    """
    import json

    assert isinstance(result, tuple) and len(result) == 3, repr(result)[:200]
    status, _headers, payload = result
    if isinstance(payload, (bytes, bytearray)):
        try:
            return int(status), json.loads(bytes(payload).decode("utf-8"))
        except Exception:
            return int(status), {}
    if isinstance(payload, dict):
        return int(status), payload
    return int(status), {}


def _ckpt_threads(thread_ids):
    """直接查库确认这些 thread_id 的 checkpoint 行数（不信任应用层）。"""
    import psycopg

    dsn = fixed_dsn("ckpt")
    out = {}
    with psycopg.connect(ISO._plain(dsn), autocommit=True) as conn:
        with conn.cursor() as cur:
            for tid in thread_ids:
                cur.execute("select count(*) from checkpoints where thread_id = %s",
                            (tid,))
                ck = int(cur.fetchone()[0])
                cur.execute("select count(*) from checkpoint_writes where thread_id = %s",
                            (tid,))
                wr = int(cur.fetchone()[0])
                out[tid] = {"checkpoints": ck, "writes": wr}
    return out


# --------------------------------------------------------------------------- #
# 0. 环境身份：先证明跑在哪，再谈结论
# --------------------------------------------------------------------------- #
def test_b00_fixed_databases_identity(pg_harness_evidence):
    """三个 DSN 必须真的指向三个不同的固定库（不是生产库、不是同一个库）。"""
    seen = set()
    for kind, env_name in PG_ENV.items():
        dsn = fixed_dsn(kind)
        assert dsn, env_name + " is not set"
        ident = ISO.database_identity(dsn)
        assert ident["version"].lower().startswith("postgresql"), ident
        assert ident["database"] == ISO.FIXED_DBS[kind], (
            env_name + " points at " + ident["database"]
            + ", expected " + ISO.FIXED_DBS[kind])
        seen.add(ident["database"])
    assert len(seen) == 3, "core/biz/ckpt must be three distinct databases: " + repr(seen)


def test_b00b_whitelist_gate_rejects_foreign_database():
    """清理闸门：连到白名单外的库必须拒绝，而不是"尽力而为"。"""
    # 用维护库 postgres 构造一个"非白名单"DSN：闸门必须 raise。
    dsn = fixed_dsn("ckpt")
    foreign = ISO._plain(dsn).rsplit("/", 1)[0] + "/postgres"
    with pytest.raises(RuntimeError) as exc:
        ISO.assert_test_database(foreign)
    assert "whitelist" in str(exc.value).lower()


def test_b00c_purge_refuses_non_test_thread_ids():
    """只允许删带测试前缀的 thread_id：误传生产 id 必须被拒。"""
    dsn = fixed_dsn("ckpt")
    ev = ISO.purge_threads(dsn, ["PG-T-CONFIRM", "some-real-user-thread"],
                           scope="guard-test")
    assert ev.ok is False, "non-test thread ids must be refused"
    assert "refusing" in ev.error.lower()


# --------------------------------------------------------------------------- #
# 1. 真实跑一遍：PG 上 interrupt -> CONFIRM 单次写入
# --------------------------------------------------------------------------- #
def test_b01_interrupt_confirm_writes_once_on_fixed_db(pg_scope, tmp_path):
    with pg_scope.app(tmp_path) as ctx:
        tid = ctx.thread("confirm")
        st, body = _body(_start(ctx.app_obj, tid))
        assert st == 200 and body.get("ok") is True, body
        assert "human_confirm" in (body.get("next") or [])
        before_count = int(body.get("difficulty_count") or 0)

        st2, body2 = _body(_resume(ctx.app_obj, tid, "CONFIRM"))
        assert st2 == 200 and body2.get("ok") is True, body2
        assert body2.get("created") is True
        # 断言**增量**而不是绝对值：固定库是复用的，别的测试（例如盘点
        # 分类测试）可能在同一库里留下行。断言 +1 才是这个用例真正要证明的
        # 事（"确认恰好写入一条困难记录"），断言 ==1 反而会让用例依赖执行顺序
        # ——R22C4 实测：单跑通过、与盘点测试同跑时失败。
        assert body2.get("difficulty_count") == before_count + 1, (
            "CONFIRM must write exactly one difficulty record: "
            + str(before_count) + " -> " + str(body2.get("difficulty_count")))

        # 清理前的真实行数（证明这个用例真的写了 PG）
        rows = _ckpt_threads([tid])
        assert rows[tid]["checkpoints"] >= 1
        assert rows[tid]["writes"] >= 1

    # teardown 之后：这个 thread_id 必须一条不剩
    after = _ckpt_threads([tid])
    assert after[tid] == {"checkpoints": 0, "writes": 0}, after
    # 迁移元数据必须完整
    ok, n = ISO.migrations_intact(fixed_dsn("ckpt"))
    assert ok and n > 0, "checkpoint_migrations must survive cleanup"


# --------------------------------------------------------------------------- #
# 2. 不同 thread_id 的状态互相独立（同一固定库内）
# --------------------------------------------------------------------------- #
def test_b02_two_threads_are_isolated(pg_scope, tmp_path):
    with pg_scope.app(tmp_path) as ctx:
        tid_a = ctx.thread("iso-a")
        tid_b = ctx.thread("iso-b")

        st_a, body_a = _body(_start(ctx.app_obj, tid_a, headers=SA))
        st_b, body_b = _body(_start(ctx.app_obj, tid_b, headers=SB))
        assert st_a == 200 and body_a.get("ok") is True, body_a
        assert st_b == 200 and body_b.get("ok") is True, body_b

        # 两条 thread 各自有数据，且提案互不相同
        rows = _ckpt_threads([tid_a, tid_b])
        assert rows[tid_a]["checkpoints"] >= 1
        assert rows[tid_b]["checkpoints"] >= 1

        prop_a = _latest_proposal(tid_a)
        prop_b = _latest_proposal(tid_b)
        assert prop_a and prop_b
        assert prop_a["proposal_id"] != prop_b["proposal_id"]
        assert prop_a["owner_user_id"] != prop_b["owner_user_id"]

        # 交叉确认必须被拒（B 确认 A 的 thread），且不改变 A 的可恢复性。
        # 应用层是**抛 ContractError**（HTTP 层才转成 403 响应体），
        # 所以这里断言异常类型与失败码，而不是断言返回字典。
        from src.contracts import ContractError, FailCode

        with pytest.raises(ContractError) as exc:
            _resume(ctx.app_obj, tid_a, "CONFIRM", headers=SB)
        assert exc.value.fail_code == FailCode.FAIL_AUTHZ, exc.value

        # A 仍能确认自己的
        st_ok, body_ok = _body(_resume(ctx.app_obj, tid_a, "CONFIRM", headers=SA))
        assert st_ok == 200 and body_ok.get("ok") is True, body_ok

        # B 的 thread 未被 A 的确认影响：仍然停在等待确认
        prop_b2 = _latest_proposal(tid_b)
        assert prop_b2 and prop_b2["owner_user_id"] == prop_b["owner_user_id"]

    rows_after = _ckpt_threads([tid_a, tid_b])
    assert rows_after[tid_a] == {"checkpoints": 0, "writes": 0}, rows_after
    assert rows_after[tid_b] == {"checkpoints": 0, "writes": 0}, rows_after


def _latest_proposal(thread_id):
    """从 saver 的还原接口读最新提案（走序列化还原，等价于生产读取路径）。"""
    from src.agent.checkpointer import make_checkpointer

    dsn = fixed_dsn("ckpt")
    with make_checkpointer(dsn) as saver:
        tuple_ = saver.get_tuple({"configurable": {"thread_id": thread_id}})
        if tuple_ is None:
            return None
        values = tuple_.checkpoint.get("channel_values") or {}
        prop = values.get("pending_proposal")
        return prop if isinstance(prop, dict) else None


# --------------------------------------------------------------------------- #
# 3. 清理必须精确：不碰别人的 thread
# --------------------------------------------------------------------------- #
def test_b03_cleanup_is_thread_scoped(pg_scope, tmp_path):
    keep = ISO.new_thread_id("keeper")
    try:
        with pg_scope.app(tmp_path) as ctx:
            tid = ctx.thread("purge")
            _body(_start(ctx.app_obj, tid))
            _body(_start(ctx.app_obj, keep))
            before = _ckpt_threads([tid, keep])
            assert before[tid]["checkpoints"] >= 1
            assert before[keep]["checkpoints"] >= 1

        # 只删 tid（pg_scope 的 teardown 只登记了 tid）
        after = _ckpt_threads([tid, keep])
        assert after[tid] == {"checkpoints": 0, "writes": 0}, after
        assert after[keep]["checkpoints"] >= 1, "other thread must survive"
    finally:
        # keep 由本用例显式清理
        ISO.purge_threads(fixed_dsn("ckpt"), [keep], scope="explicit")


# --------------------------------------------------------------------------- #
# 4. 迁移记录保持完整 + 可复用性
# --------------------------------------------------------------------------- #
def test_b04_migrations_survive_and_saver_still_works(pg_scope, tmp_path):
    dsn = fixed_dsn("ckpt")
    ok0, n0 = ISO.migrations_intact(dsn)
    assert ok0 and n0 > 0, "precondition: migrations must exist"

    with pg_scope.app(tmp_path) as ctx:
        tid = ctx.thread("reuse")
        _body(_start(ctx.app_obj, tid))

    ok1, n1 = ISO.migrations_intact(dsn)
    assert ok1, "migrations disappeared after cleanup"
    assert n1 == n0, "migrations count changed: " + str(n0) + " -> " + str(n1)

    # 清理后 saver 仍可正常 setup/写入（证明库还能复用）
    from src.agent.checkpointer import make_checkpointer
    from langgraph.checkpoint.base import empty_checkpoint

    probe_tid = ISO.new_thread_id("reuse-probe")
    try:
        with make_checkpointer(dsn) as saver:
            cfg = {"configurable": {"thread_id": probe_tid, "checkpoint_ns": ""}}
            saver.put(cfg, empty_checkpoint(),
                      {"source": "input", "step": -1, "writes": None, "parents": {}}, {})
        assert _ckpt_threads([probe_tid])[probe_tid]["checkpoints"] >= 1
    finally:
        ISO.purge_threads(dsn, [probe_tid], scope="explicit")


# --------------------------------------------------------------------------- #
# 5. 结构盘点：表/列/主键（清理 SQL 必须与真实结构一致）
# --------------------------------------------------------------------------- #
def test_b05_checkpoint_tables_and_cleanup_sql_match_reality():
    """清理 SQL 依赖 thread_id 列；这个测试把"依赖"变成可执行断言。"""
    import psycopg

    dsn = fixed_dsn("ckpt")
    with psycopg.connect(ISO._plain(dsn), autocommit=True) as conn:
        with conn.cursor() as cur:
            for table in ISO.CHECKPOINT_TABLES:
                cur.execute("""
                    select count(*) from information_schema.columns
                     where table_schema='public' and table_name=%s
                       and column_name='thread_id'
                """, (table,))
                assert cur.fetchone()[0] == 1, table + " must have thread_id"
            # 迁移表存在且有行，且**没有** thread_id（它不是按 thread 清理的东西）
            cur.execute("""
                select count(*) from information_schema.columns
                 where table_schema='public' and table_name='checkpoint_migrations'
                   and column_name='thread_id'
            """)
            assert cur.fetchone()[0] == 0, "checkpoint_migrations must never be thread-scoped"


# --------------------------------------------------------------------------- #
# 6. 清理事件可追溯（结构化日志，不静默）
# --------------------------------------------------------------------------- #
def test_b06_cleanup_events_are_traceable():
    """每次清理都必须留下可检查的记录（成功也要有）。"""
    for ev in ISO.events():
        assert set(["scope", "database", "target", "ok", "deleted",
                    "elapsed_ms", "ts"]).issubset(ev.keys()), ev
    # 清理失败必须能被单独筛出来（本用例只断言接口可用，不制造失败）
    assert isinstance(ISO.failed_events(), list)
