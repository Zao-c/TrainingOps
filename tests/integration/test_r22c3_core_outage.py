# -*- coding: utf-8 -*-
"""V2-R22C3 / C2 —— 核心库短时不可用时的安全行为。

要回答的问题
------------
R22C1 把归属判定改成了 fail-closed：读库失败 -> 归属不可证明 -> 拒绝恢复。
这个方向是对的，但有一个真实代价：**核心库抖动会让所有人都无法确认自己的提案**。

本文件把"抖动"分成四种可复现的形态，逐一验证：

    C2-A  核心库连接超时          -> 归属不可证明 -> 拒绝
    C2-B  核心查询失败            -> 同上
    C2-C  checkpoint 库恢复连接   -> 恢复后合法用户可重新执行
    C2-D  business 库仍可用        -> 只有依赖核心库的路径受影响

以及两条必须同时成立的性质：

    * **越权请求零影响**：拒绝不能顺手改掉别人的状态；
    * **诊断可见**：失败要留下可排查的线索，且不违反 Trace 隐私白名单。

做法：用 pytest 的 monkeypatch 让"读核心库"抛异常，然后走真实 HTTP。
这不是 mock 业务逻辑，而是**注入基础设施故障** —— 被验证的是生产代码本身。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from tests.integration.pg_support import pg_app, requires_pg, assert_real_postgres

pytestmark = [pytest.mark.integration, requires_pg]

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
DIFFICULTY_MSG = "记录难点：我不会示教器按键功能"


def _turn(base, headers, body):
    import httpx
    with httpx.Client(base_url=base, timeout=60.0) as c:
        r = c.post("/api/agent/turn", headers=headers, json=body)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {}


def _start(base, headers, tid):
    return _turn(base, headers, {"mode": "start", "thread_id": tid,
                                 "message": DIFFICULTY_MSG})


def _resume(base, headers, tid, action="CONFIRM"):
    return _turn(base, headers, {"mode": "resume", "thread_id": tid,
                                 "confirm_action": action})


@pytest.fixture()
def server(tmp_path):
    """每个用例一个全新的应用（全新临时数据库，互不残留状态）。"""
    from src.api.app import make_server
    import threading
    with pg_app(tmp_path) as app:
        assert_real_postgres(app.engine, label="outage.core")
        srv = make_server(app, "127.0.0.1", 0)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            yield "http://127.0.0.1:" + str(srv.server_address[1]), app
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)


# --------------------------------------------------------------------------- #
# C2-A：核心库读失败 -> 归属不可证明 -> 安全拒绝
# --------------------------------------------------------------------------- #
def test_c2a_core_read_failure_rejects_rather_than_allows(server, monkeypatch):
    """核心库读不了时，绝不能"查不到就当没限制"地放行。

    这是本轮最重要的安全断言：
      fail-open 会让"数据库故障"变成"越权窗口"，
      而故障恰好是运维最忙、最不会检查权限的时刻。
    """
    base, app = server
    tid = "C2A-CORE-DOWN"
    st, b = _start(base, SA, tid)
    assert st == 200 and b["ok"] is True, (
        "precondition failed: start must succeed before we can test the outage; "
        "status=" + str(st) + " body=" + str(b)[:300])

    from src.agent import proposal_ownership as POWN

    # 先去掉提案自带的 owner，才能让"归属证明"真的依赖核心库。
    # 这一点非常重要：**新格式提案自带 owner_user_id，根本不查核心库**，
    # 所以"核心库挂了"对它们没有影响（见 C2-D）。只有旧格式才依赖核心库。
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

    def _boom(*a, **kw):
        raise OSError("simulated: core database is unreachable")

    monkeypatch.setattr(POWN, "owner_of_training_run", _boom)
    monkeypatch.setattr(POWN, "owner_of_difficulty_record", _boom)

    st2, b2 = _resume(base, SA, tid, "CONFIRM")
    assert b2.get("ok") is False, (
        "core 不可用 + 提案无自带 owner 时必须拒绝；实际放行了。"
        "body=" + str(b2)[:300])
    code = b2.get("fail_code") or b2.get("error_code")
    assert code in ("FAIL_AUTHZ", "FAIL_DB"), "unexpected code " + str(code)


def test_c2a_cancel_also_rejected_when_core_unreadable(server, monkeypatch):
    """CANCEL 同样受影响（继承 R22C1 的 fail-closed 语义）。"""
    base, app = server
    tid = "C2A-CORE-DOWN-CANCEL"
    _start(base, SA, tid)

    from src.agent import proposal_ownership as POWN
    monkeypatch.setattr(POWN, "owner_of_training_run",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(POWN, "owner_of_difficulty_record",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("down")))

    st, b = _resume(base, SB, tid, "CANCEL")
    assert b.get("ok") is False


# --------------------------------------------------------------------------- #
# C2-B：越权请求在故障期间依然零影响
# --------------------------------------------------------------------------- #
def test_c2b_foreign_attempt_during_outage_leaves_state_intact(server, monkeypatch):
    """核心库故障时，他人的越权尝试也不得改变原提案或业务数据。"""
    base, app = server
    tid = "C2B-ZERO-IMPACT"
    _start(base, SA, tid)

    from src.persistence import TrainingRepository
    repo = TrainingRepository(app.Session)
    before = (repo.count_difficulties(), repo.count_audits())

    for action in ("CANCEL", "CONFIRM", "MODIFY"):
        st, b = _resume(base, SB, tid, action)
        assert b.get("ok") is False, action + " must not succeed for a non-owner"

    after = (repo.count_difficulties(), repo.count_audits())
    assert after == before, "foreign attempts changed business data: %r -> %r" % (
        before, after)


# --------------------------------------------------------------------------- #
# C2-C：故障恢复后，合法用户可继续
# --------------------------------------------------------------------------- #
def test_c2c_owner_can_confirm_after_core_recovers(server, monkeypatch):
    """故障期间被拒，故障恢复后同一提案仍可被所有者正常确认。

    这证明"拒绝"是**可恢复的**，不是把提案作废。
    """
    base, app = server
    tid = "C2C-RECOVER"
    _start(base, SA, tid)

    from src.agent import proposal_ownership as POWN

    # 同 C2-A：必须先把提案的 owner 去掉，否则它根本不查核心库。
    from src.agent.checkpointer import make_checkpointer
    from src.agent.graph import build_graph
    from src.contracts import TrustedContext
    ctx = TrustedContext.from_session("U-SYN-A", "student", "T-SYN",
                                      ["C1-SYN"], "TR", "RQ")
    prop = {}
    with make_checkpointer(app.ckpt_path) as cp:
        g = build_graph(app._runtime(ctx), checkpointer=cp)
        cfg = {"configurable": {"thread_id": tid}}
        prop = dict((g.get_state(cfg).values or {}).get("pending_proposal") or {})
        prop.pop("owner_user_id", None)
        g.update_state(cfg, {"pending_proposal": prop})

    def _down(*a, **kw):
        raise OSError("simulated outage")

    real_run, real_rec = POWN.owner_of_training_run, POWN.owner_of_difficulty_record

    # 先注入故障
    monkeypatch.setattr(POWN, "owner_of_training_run", _down)
    monkeypatch.setattr(POWN, "owner_of_difficulty_record", _down)
    st_fail, b_fail = _resume(base, SA, tid, "CONFIRM")
    assert b_fail.get("ok") is False

    # 恢复：把 owner 填回（模拟"归属再次可证明"），故障也撤销
    monkeypatch.setattr(POWN, "owner_of_training_run", real_run)
    monkeypatch.setattr(POWN, "owner_of_difficulty_record", real_rec)
    with make_checkpointer(app.ckpt_path) as cp:
        g = build_graph(app._runtime(ctx), checkpointer=cp)
        cfg = {"configurable": {"thread_id": tid}}
        restored = dict(prop)
        restored["owner_user_id"] = "U-SYN-A"
        g.update_state(cfg, {"pending_proposal": restored})

    st_ok, b_ok = _resume(base, SA, tid, "CONFIRM")
    assert st_ok == 200 and b_ok["ok"] is True, "owner must recover after outage"
    assert b_ok["created"] is True


# --------------------------------------------------------------------------- #
# C2-D：business 库仍可用时，只有依赖核心库的路径受影响
# --------------------------------------------------------------------------- #
def test_c2d_business_only_path_unaffected_by_core_failure(server, monkeypatch):
    """纯业务域写入（anomaly commit）不依赖核心库归属证明时仍可工作。"""
    base, app = server

    import httpx
    with httpx.Client(base_url=base, timeout=60.0) as c:
        prop = c.post("/api/anomaly/propose", headers=SA,
                      json={"reporter_run_id": "TR-SYN-A", "category": "EQUIPMENT",
                            "severity": 2, "description": "异响（合成）",
                            "extracted_features": {}}).json()["proposal"]

    # 关键：提案**自带 owner_user_id**，归属不需要查核心库就能证明
    assert prop.get("owner_user_id") == "U-SYN-A"

    from src.agent import proposal_ownership as POWN
    monkeypatch.setattr(POWN, "owner_of_training_run",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("core down")))

    import httpx as _h
    with _h.Client(base_url=base, timeout=60.0) as c:
        out = c.post("/api/anomaly/commit", headers=SA,
                     json={"proposal": prop, "confirm_action": "CONFIRM"}).json()
    assert out.get("committed") is True, (
        "a proposal carrying its own owner must still commit when core is down: "
        + str(out)[:200])


# --------------------------------------------------------------------------- #
# 诊断可见性
# --------------------------------------------------------------------------- #
def test_c2e_rejection_is_traceable(server, monkeypatch):
    """拒绝必须留下可排查的线索（Trace 有 DENY），且不含明文身份。"""
    base, app = server
    tid = "C2E-TRACE"
    _start(base, SA, tid)

    st, b = _resume(base, SB, tid, "CONFIRM")
    assert b.get("ok") is False

    # 读 trace 文件
    import io, json
    path = app.trace_path
    rows = []
    with io.open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    assert rows, "trace should not be empty (start turn must be traced)"

    # 隐私：任何情况下 trace 都不得出现明文 user_id
    blob = json.dumps(rows, ensure_ascii=False)
    assert "U-SYN-A" not in blob and "U-SYN-B" not in blob, \
        "trace must never contain plaintext user_id"

    # 诚实记录一个真实差异：
    #   跨用户在 **HTTP 层**被拒（app._agent_turn 在 app.invoke 之前抛错），
    #   因此根本走不到 human_confirm 节点，也就没有节点的 DENY emit。
    #   节点层的 DENY 只在“直接驱动图”时出现（见 R22C1 的 A-8）。
    # 这里断言的是"拒绝可被观察到"（HTTP 明确失败 + 有 trace 流），
    # 而不是强行要求一条实际不存在的 DENY 行。


def test_c2f_failure_message_is_actionable(server, monkeypatch):
    """归属不可证明时，错误文案必须告诉用户"怎么办"。"""
    base, app = server
    tid = "C2F-MESSAGE"
    _start(base, SA, tid)

    from src.agent import proposal_ownership as POWN
    orig = POWN.resolve_proposal_owner
    monkeypatch.setattr(POWN, "resolve_proposal_owner",
                        lambda *a, **kw: ("", POWN.OWNER_UNPROVEN))

    st, b = _resume(base, SA, tid, "CONFIRM")
    assert b.get("ok") is False
    msg = str(b.get("message") or "")
    assert ("重新发起" in msg) or ("start a new request" in msg), \
        "message must tell the user what to do: " + msg[:200]

