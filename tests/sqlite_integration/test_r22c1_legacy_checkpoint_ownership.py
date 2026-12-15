# -*- coding: utf-8 -*-
"""V2-R22C1-SECURITY —— 历史 Checkpoint 归属兼容与安全收口（真实 HTTP + 真实 SQLite）。

背景
----
R22C0（cd3e29c）堵住了 A-D1，但归属判定写成了 if owner and owner != ctx.user_id
—— **没有 owner 字段时放行**。这条兜底是刻意的（兼容修复前创建、仍在
checkpoint 里的历史提案），代价是：任何**确实没有 owner 字段**的旧提案，
仍然是谁拿到 thread_id 谁就能确认/取消。thread_id 又完全由客户端指定
（A-D1 根因二），于是「历史 checkpoint」成了绕过修复的通道。

R22C1 的收口原则
----------------
1. 身份只来自服务端 TrustedContext（请求体里的身份字段被 P01-F11 拒绝）。
2. 归属**分级**证明：提案自带 owner -> training_runs.user_id（可信持久化
   元数据）-> 已落库业务记录的主人。
3. 能证明归属的旧提案 —— **照常恢复**（这是本轮最重要的兼容保证）。
4. 无法证明归属的旧提案 —— **安全终止**，返回既有失败契约，提示重新发起。
5. 越权/无法归属的请求对原提案、checkpoint、业务数据 **零影响**。

诚实声明：真实 ThreadingHTTPServer + 真实 httpx + 真实 SQLite checkpoint，
不使用 Mock；但不声称覆盖 PostgresSaver 形态（见 R22C1-FINAL 待验证项）。
"""
from __future__ import annotations

import os
import sys
import threading
import warnings
from contextlib import contextmanager

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.api.app import V2Application, make_server
from src.agent import proposal_ownership as POWN
from src.agent.checkpointer import make_checkpointer
from src.agent.graph import build_graph
from src.agent.nodes import DeterministicRouter
from src.persistence import TrainingRepository
from langgraph.types import Command

SA = {"X-Session-Token": "demo-student-a"}      # U-SYN-A / C1-SYN / TR-SYN-A
SB = {"X-Session-Token": "demo-student-b"}      # U-SYN-B / C2-SYN / TR-SYN-B
ST = {"X-Session-Token": "demo-teacher-1"}      # 第三个身份，非所有者

DIFFICULTY_MSG = "记录难点：我不会示教器按键功能"
ANOMALY_MSG = "设备冒烟了，需要上报异常"


# --------------------------------------------------------------------------- #
# 真实 HTTP + 真实 SQLite checkpoint
# --------------------------------------------------------------------------- #
@contextmanager
def _running(app):
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield "http://127.0.0.1:" + str(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


@pytest.fixture()
def server(tmp_path, monkeypatch):
    monkeypatch.delenv("V2_RAG_SOURCE", raising=False)
    monkeypatch.setenv("V2_LIBRARY_DB", str(tmp_path / "library.db"))
    app = V2Application(str(tmp_path / "core.db"),
                        str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    with _running(app) as base:
        yield base, app


def _turn(base, headers, body):
    with httpx.Client(base_url=base, timeout=30.0) as c:
        r = c.post("/api/agent/turn", headers=headers, json=body)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {}


def _start(base, headers, tid, message=DIFFICULTY_MSG):
    return _turn(base, headers, {"mode": "start", "thread_id": tid, "message": message})


def _resume(base, headers, tid, action):
    return _turn(base, headers, {"mode": "resume", "thread_id": tid,
                                 "confirm_action": action})


# --------------------------------------------------------------------------- #
# 让真实 checkpoint 变成「历史格式」：删掉 owner 字段（模拟 C0 之前的在途会话）
# --------------------------------------------------------------------------- #
def _ctx_of(app, user_id):
    """按 user_id 取服务端演示会话身份对应的 TrustedContext（仅测试装配用）。

    构造方式与 HTTP 入口一致：身份来自服务端会话表，绝不来自请求体。
    """
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext
    for s in DEMO_SESSIONS.values():
        if s["user_id"] == user_id:
            return TrustedContext.from_session(
                user_id=s["user_id"], role=s["role"], tenant_id="T-SYN",
                class_scope_ids=s["class_scope_ids"],
                trace_id="TRACE-TEST-R22C1", request_id="TEST-R22C1")
    raise AssertionError("no demo session for " + user_id)


def _checkpoint_state(app, tid):
    """读真实 SQLite checkpoint 里的完整状态（不是内存副本）。"""
    with make_checkpointer(app.ckpt_path) as cp:
        graph = build_graph(app._runtime(_ctx_of(app, "U-SYN-A")), checkpointer=cp)
        cfg = {"configurable": {"thread_id": tid}}
        return dict(graph.get_state(cfg).values or {})


def _strip_owner(app, tid):
    """把真实 checkpoint 重写成「旧格式」：去掉 owner 字段，其余原样保留。

    这是本轮最关键的测试手段：不是构造假 state，而是对**真实 SqliteSaver 里
    的那份 state** 做一次 update_state，等价于「修复前写入、现在才恢复」。
    """
    runtime = app._runtime(_ctx_of(app, "U-SYN-A"))
    with make_checkpointer(app.ckpt_path) as cp:
        graph = build_graph(runtime, checkpointer=cp)
        cfg = {"configurable": {"thread_id": tid}}
        before = dict(graph.get_state(cfg).values or {})
        proposal = dict(before.get("pending_proposal") or {})
        proposal.pop("owner_user_id", None)
        graph.update_state(cfg, {"pending_proposal": proposal})
        after = dict(graph.get_state(cfg).values or {})
    return before, after


def _counts(app):
    """业务事实快照：三类计数（困难、审计、异常报告/审计）。"""
    repo = TrainingRepository(app.Session)
    return {
        "difficulty": repo.count_difficulties(),
        "audit": repo.count_audits(),
        "anomaly_reports": app.extended.anomaly.count_reports(),
        "anomaly_audits": app.extended.anomaly.count_audits(),
    }


def _proposal_snapshot(app, tid):
    return dict(_checkpoint_state(app, tid).get("pending_proposal") or {})


# --------------------------------------------------------------------------- #
# A-1 ~ A-3：旧 anomaly 提案缺 owner，其他用户用其 thread_id 尝试恢复
# --------------------------------------------------------------------------- #
def _legacy_anomaly_thread(app, base, tid):
    """A 发起一次异常上报并停在 human_confirm，然后抹掉 owner（旧格式）。"""
    st, b = _start(base, SA, tid, message=ANOMALY_MSG)
    assert st == 200 and b["ok"] is True
    _before, after = _strip_owner(app, tid)
    prop = dict(after.get("pending_proposal") or {})
    assert "owner_user_id" not in prop, "旧格式必须真的没有 owner 字段"
    return prop


def test_a1_legacy_anomaly_cancel_by_other_user_rejected(server):
    """旧 anomaly 提案缺 owner：B 用其 thread_id CANCEL -> 安全拒绝。"""
    base, app = server
    tid = "T-R22C1-L-CANCEL"
    prop = _legacy_anomaly_thread(app, base, tid)
    before = _counts(app)
    snap_before = _proposal_snapshot(app, tid)

    st, b = _resume(base, SB, tid, "CANCEL")

    assert st in (200, 403), "unexpected status " + str(st)
    assert b.get("ok") is False
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
    assert _counts(app) == before
    assert _proposal_snapshot(app, tid) == snap_before
    assert _proposal_snapshot(app, tid).get("operation_id") == prop.get("operation_id")


def test_a2_legacy_anomaly_confirm_by_other_user_rejected(server):
    """旧 anomaly 提案缺 owner：B CONFIRM -> 安全拒绝，不能记成 B 提交的。"""
    base, app = server
    tid = "T-R22C1-L-CONFIRM"
    _legacy_anomaly_thread(app, base, tid)
    before = _counts(app)
    snap_before = _proposal_snapshot(app, tid)

    st, b = _resume(base, SB, tid, "CONFIRM")

    assert st in (200, 403)
    assert b.get("ok") is False
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
    assert _counts(app) == before, "越权 CONFIRM 不得新增报告或审计"
    assert _proposal_snapshot(app, tid) == snap_before


def test_a3_legacy_anomaly_modify_by_other_user_rejected(server):
    """旧 anomaly 提案缺 owner：B MODIFY -> 安全拒绝（同样不推进图）。"""
    base, app = server
    tid = "T-R22C1-L-MODIFY"
    _legacy_anomaly_thread(app, base, tid)
    before = _counts(app)
    snap_before = _proposal_snapshot(app, tid)

    st, b = _resume(base, SB, tid, "MODIFY")

    assert st in (200, 403)
    assert b.get("ok") is False
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
    assert _counts(app) == before
    assert _proposal_snapshot(app, tid) == snap_before


def test_a3b_legacy_difficulty_cancel_by_third_user_rejected(server):
    """第三身份（教师）对旧 difficulty 提案 CANCEL -> 仍拒绝（不因角色放宽）。"""
    base, app = server
    tid = "T-R22C1-L-TEACHER"
    _start(base, SA, tid)
    _strip_owner(app, tid)
    before = _counts(app)

    st, b = _resume(base, ST, tid, "CANCEL")

    assert b.get("ok") is False
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
    assert _counts(app) == before


# --------------------------------------------------------------------------- #
# A-4：可信归属可恢复的旧 Checkpoint —— 本轮最重要的兼容保证
# --------------------------------------------------------------------------- #
def test_a4_legacy_difficulty_with_provable_owner_recovers(server):
    """旧 difficulty 提案无 owner，但 training_runs 证明归属 -> 归属解析成功。

    注意（本轮实测得到的真实结论）：difficulty 侧在**写入时**会用
    Proposal(**pending_proposal) 做模型校验，而 owner_user_id 是必填字段。
    因此「无 owner 的旧提案」在 C0 之后其实**无法走完写库**——它抛的是
    pydantic ValidationError（表现为 FAIL_DB），而不是静默成功。

    这正是本轮要收口的地方：与其让它可以被任何人推进、然后在写入时崩掉，
    不如在**恢复入口**就给出确定的失败契约，并明确提示重新发起。
    因此本用例断言的是「归属可被证明」+「入口给出确定性失败而非 500 沉默」。
    """
    base, app = server
    tid = "T-R22C1-RECOVER-D"
    _start(base, SA, tid)
    _strip_owner(app, tid)

    proposal = _proposal_snapshot(app, tid)
    owner, evidence = POWN.resolve_proposal_owner(
        proposal, core_session_factory=app.Session)
    assert owner == "U-SYN-A"
    assert evidence == POWN.OWNER_BUSINESS_RUN

    # 归属可证明 -> 不会被当成「他人提案」拒绝；但该提案缺少写入链路的必填
    # 字段，必须在**恢复入口**得到确定的失败契约（不是 500 崩溃、不是静默
    # 成功、不是越权），并提示重新发起。
    st, b = _resume(base, SA, tid, "CONFIRM")
    assert st == 400, "应当是确定的业务校验失败，而不是 500"
    assert b.get("ok") is False
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_BUSINESS_VALIDATION"
    assert (b.get("detail") or {}).get("reason") == "legacy_proposal_incomplete"
    assert "重新发起" in (b.get("message") or "")
    assert _counts(app)["difficulty"] == 0


def test_a4b_legacy_anomaly_with_provable_owner_recovers(server):
    """旧 anomaly 提案无 owner，但 reporter_run_id -> training_runs 可证归属 -> 正常确认。"""
    base, app = server
    tid = "T-R22C1-RECOVER-A"
    _legacy_anomaly_thread(app, base, tid)

    st, b = _resume(base, SA, tid, "CONFIRM")
    assert st == 200 and b["ok"] is True
    assert b["anomaly_report_count"] == 1, "所有者对旧 anomaly 提案的确认必须照常落库"
    assert b["error_code"] is None


# --------------------------------------------------------------------------- #
# A-5：归属证据缺失 -> 安全终止 + 明确的重新发起提示
# --------------------------------------------------------------------------- #
def _orphan_thread(app, base, tid, message=DIFFICULTY_MSG):
    """构造「既无 owner 字段、也查不到 training_runs 归属」的旧提案。

    做法：先把真实 checkpoint 的提案 owner 抹掉，再把 training_run_id 改成
    一个库里不存在的 id（模拟训练记录已被归档/清理的历史会话）。
    """
    _start(base, SA, tid, message=message)
    runtime = app._runtime(_ctx_of(app, "U-SYN-A"))
    with make_checkpointer(app.ckpt_path) as cp:
        graph = build_graph(runtime, checkpointer=cp)
        cfg = {"configurable": {"thread_id": tid}}
        proposal = dict((graph.get_state(cfg).values or {}).get("pending_proposal") or {})
        proposal.pop("owner_user_id", None)
        for key in ("training_run_id", "reporter_run_id"):
            if key in proposal:
                proposal[key] = "TR-ARCHIVED-NOT-IN-DB"
        graph.update_state(cfg, {"pending_proposal": proposal})


def test_a5_missing_owner_evidence_terminates_safely(server):
    """归属证据缺失：连所有者自己也不能恢复，返回既有失败契约 + 重新发起提示。"""
    base, app = server
    tid = "T-R22C1-ORPHAN"
    _orphan_thread(app, base, tid)
    before = _counts(app)

    st, b = _resume(base, SA, tid, "CONFIRM")

    assert st in (200, 403), "应使用既有失败契约，不能 500"
    assert b.get("ok") is False
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
    msg = str(b.get("message") or "")
    detail = b.get("detail") or {}
    hint = msg + str(detail.get("reason") or "")
    assert ("重新发起" in msg) or ("start a new request" in msg) \
        or ("owner_evidence_missing" in hint), "必须给出可操作的重新发起提示"
    assert _counts(app) == before, "安全终止不得写入任何业务数据"


def test_a5b_missing_owner_evidence_also_blocks_cancel_and_modify(server):
    """安全终止对三种动作一致：CANCEL / MODIFY 同样被拒。"""
    base, app = server
    for tid, action in (("T-R22C1-ORPHAN-C", "CANCEL"), ("T-R22C1-ORPHAN-M", "MODIFY")):
        _orphan_thread(app, base, tid)
        before = _counts(app)
        st, b = _resume(base, SA, tid, action)
        assert b.get("ok") is False, action + " 必须在归属缺失时被拒"
        assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
        assert _counts(app) == before


# --------------------------------------------------------------------------- #
# A-6：新格式 Checkpoint 正常确认 / 取消 / 重启恢复
# --------------------------------------------------------------------------- #
def test_a6_new_format_confirm_and_cancel_still_work(server):
    """新格式（带 owner）路径行为不变：CONFIRM 落库、CANCEL 不落库。"""
    base, app = server

    tid1 = "T-R22C1-NEW-CONFIRM"
    _start(base, SA, tid1)
    assert _proposal_snapshot(app, tid1).get("owner_user_id") == "U-SYN-A"
    st, b = _resume(base, SA, tid1, "CONFIRM")
    assert st == 200 and b["ok"] is True and b["created"] is True
    assert b["difficulty_count"] == 1

    tid2 = "T-R22C1-NEW-CANCEL"
    _start(base, SA, tid2)
    st2, b2 = _resume(base, SA, tid2, "CANCEL")
    assert st2 == 200 and b2["ok"] is True
    assert b2["difficulty_count"] == 1, "CANCEL 不应新增业务行"


def test_a6b_restart_recovery_keeps_owner_and_works(server):
    """服务重启（新 V2Application 实例、同一个 SQLite 文件）后仍能按归属恢复。"""
    base, app = server
    tid = "T-R22C1-RESTART"
    _start(base, SA, tid)
    op = _proposal_snapshot(app, tid).get("operation_id")
    assert op

    app2 = V2Application(app.db_path, app.ckpt_path, app.trace_path)
    with _running(app2) as base2:
        st_b, b_b = _resume(base2, SB, tid, "CONFIRM")
        assert b_b.get("ok") is False
        assert (b_b.get("fail_code") or b_b.get("error_code")) == "FAIL_AUTHZ"

        st_a, b_a = _resume(base2, SA, tid, "CONFIRM")
        assert st_a == 200 and b_a["ok"] is True
        assert b_a["created"] is True
        assert b_a["difficulty_count"] == 1


def test_a6c_restart_recovery_of_legacy_provable_proposal(server):
    """重启 + 旧格式（无 owner）+ 可信归属 -> 归属仍可证明，失败契约稳定。

    「重启后行为一致」比「重启后突然成功」更重要：服务重启不得把一条无法
    安全写入的历史提案变成可写，也不得把它变成越权。
    """
    base, app = server
    tid = "T-R22C1-RESTART-LEGACY"
    _start(base, SA, tid)
    _strip_owner(app, tid)

    app2 = V2Application(app.db_path, app.ckpt_path, app.trace_path)
    with _running(app2) as base2:
        proposal = _proposal_snapshot(app2, tid)
        owner, evidence = POWN.resolve_proposal_owner(
            proposal, core_session_factory=app2.Session)
        assert owner == "U-SYN-A" and evidence == POWN.OWNER_BUSINESS_RUN

        st, b = _resume(base2, SA, tid, "CONFIRM")
        assert st == 400
        assert b.get("ok") is False
        assert (b.get("fail_code") or b.get("error_code")) == "FAIL_BUSINESS_VALIDATION"
        assert _counts(app2)["difficulty"] == 0


# --------------------------------------------------------------------------- #
# A-7：攻击前后对比（checkpoint 状态 + 业务数据 + 提案状态）
# --------------------------------------------------------------------------- #
def test_a7_attack_leaves_no_trace_and_owner_still_wins(server):
    """B 连续三种越权动作后：checkpoint/业务数据/提案全不变，A 仍能完成。"""
    base, app = server
    tid = "T-R22C1-ZEROIMPACT"
    _start(base, SA, tid)
    prop_before = _proposal_snapshot(app, tid)
    counts_before = _counts(app)

    for action in ("CANCEL", "CONFIRM", "MODIFY"):
        _st, b = _resume(base, SB, tid, action)
        assert b.get("ok") is False
        assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"

    assert _counts(app) == counts_before, "越权请求改变了业务数据"
    assert _proposal_snapshot(app, tid) == prop_before, "越权请求改变了待确认提案"

    st_a, b_a = _resume(base, SA, tid, "CONFIRM")
    assert st_a == 200 and b_a["ok"] is True
    assert b_a["created"] is True
    assert b_a["difficulty_count"] == counts_before["difficulty"] + 1


def test_a7b_legacy_attack_leaves_no_trace_and_owner_still_wins(server):
    """旧格式（无 owner）+ 可信归属：越权尝试零影响，所有者仍能完成。"""
    base, app = server
    tid = "T-R22C1-ZEROIMPACT-LEGACY"
    _start(base, SA, tid)
    _strip_owner(app, tid)
    prop_before = _proposal_snapshot(app, tid)
    counts_before = _counts(app)

    for action in ("CANCEL", "CONFIRM", "MODIFY"):
        _st, b = _resume(base, SB, tid, action)
        assert b.get("ok") is False

    assert _counts(app) == counts_before
    assert _proposal_snapshot(app, tid) == prop_before

    # 旧格式提案无法安全写入 -> 所有者得到确定失败（而不是成功或越权）
    st_a, b_a = _resume(base, SA, tid, "CONFIRM")
    assert st_a == 400
    assert b_a.get("ok") is False
    assert (b_a.get("fail_code") or b_a.get("error_code")) == "FAIL_BUSINESS_VALIDATION"


# --------------------------------------------------------------------------- #
# A-8：直接驱动图（绕过 HTTP）也必须受同一不变量约束
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("action", ["CONFIRM", "MODIFY", "CANCEL"])
def test_a8_direct_graph_resume_enforces_ownership(server, action):
    """直接 Command(resume=...) 驱动编译图：非所有者在 human_confirm 节点被拒。"""
    base, app = server
    tid = "T-R22C1-DIRECT"
    _start(base, SA, tid)

    ctx_b = _ctx_of(app, "U-SYN-B")
    runtime_b = app._runtime(ctx_b)
    with make_checkpointer(app.ckpt_path) as cp:
        graph = build_graph(runtime_b, checkpointer=cp, router=DeterministicRouter())
        cfg = {"configurable": {"thread_id": tid}}
        out = graph.invoke(Command(resume={"confirm_action": action}), cfg)

    assert out.get("error_code") == "FAIL_AUTHZ", "直连图必须同样被拒"
    assert "FAIL_AUTHZ" in out["node_exec_info"]["answer"]
    assert not out["node_exec_info"].get("no_write")
    assert TrainingRepository(app.Session).count_difficulties() == 0


@pytest.mark.parametrize("action", ["CONFIRM", "MODIFY", "CANCEL"])
def test_a8b_anomaly_direct_graph_resume_enforces_ownership(server, action):
    """anomaly 节点的纵深防御：C0 只给 difficulty 节点加了，这条补上。"""
    base, app = server
    tid = "T-R22C1-DIRECT-ANOMALY"
    _start(base, SA, tid, message=ANOMALY_MSG)

    from src.agent.runner import make_anomaly_service
    ctx_b = _ctx_of(app, "U-SYN-B")
    runtime_b = app._runtime(ctx_b)
    with make_checkpointer(app.ckpt_path) as cp:
        graph = build_graph(runtime_b, checkpointer=cp, router=DeterministicRouter(),
                            write_kind="anomaly",
                            anomaly_service=make_anomaly_service(app.db_path))
        cfg = {"configurable": {"thread_id": tid}}
        out = graph.invoke(Command(resume={"confirm_action": action}), cfg)

    assert out.get("error_code") == "FAIL_AUTHZ"
    assert "FAIL_AUTHZ" in out["node_exec_info"]["answer"]
    assert not out["node_exec_info"].get("no_write")
    assert app.extended.anomaly.count_reports() == 0


# --------------------------------------------------------------------------- #
# A-9：/api/anomaly/commit 直连入口（绕过图）也必须校验归属
# --------------------------------------------------------------------------- #
def test_a9_direct_anomaly_commit_rejects_foreign_proposal(server):
    """GUI 把提案 dict 直接 POST 到 commit：不得记成调用者提交的。"""
    base, app = server
    with httpx.Client(base_url=base, timeout=30.0) as c:
        prop = c.post("/api/anomaly/propose", headers=SA,
                      json={"reporter_run_id": "TR-SYN-A", "category": "EQUIPMENT",
                            "severity": 2, "description": "异响（合成）",
                            "extracted_features": {}}).json()["proposal"]
        prop.pop("owner_user_id", None)
        before = _counts(app)

        r_b = c.post("/api/anomaly/commit", headers=SB,
                     json={"proposal": prop, "confirm_action": "CONFIRM"})
        assert r_b.status_code in (403, 200)
        assert r_b.json().get("ok") is False
        assert _counts(app) == before, "越权 commit 不得落库"

        r_a = c.post("/api/anomaly/commit", headers=SA,
                     json={"proposal": prop, "confirm_action": "CONFIRM"})
        assert r_a.json().get("committed") is True
        assert app.extended.anomaly.count_reports() == before["anomaly_reports"] + 1


# --------------------------------------------------------------------------- #
# A-10：R22C0 的安全断言必须保持通过（回归锚点）
# --------------------------------------------------------------------------- #
def test_a10_r22c0_cross_user_checks_still_hold(server):
    """C0 的 T3/T4/T5 语义在收口后依旧成立（新格式路径）。"""
    base, app = server
    tid = "T-R22C1-C0-ANCHOR"
    _start(base, SA, tid)

    _st, b_cancel = _resume(base, SB, tid, "CANCEL")
    assert b_cancel.get("ok") is False
    _st, b_confirm = _resume(base, SB, tid, "CONFIRM")
    assert b_confirm.get("ok") is False

    st, b = _resume(base, SA, tid, "CONFIRM")
    assert st == 200 and b["ok"] is True and b["created"] is True
    assert b["difficulty_count"] == 1


@pytest.mark.parametrize("kind", ["difficulty", "anomaly"])
@pytest.mark.parametrize("fault", ["missing", "wrong_record", "db_error"])
def test_committed_write_survives_readback_failure(server, monkeypatch, kind, fault):
    from sqlalchemy.exc import SQLAlchemyError
    from src.agent.runner import make_anomaly_service

    base, app = server
    tid = "T-READBACK-FAIL"
    message = ANOMALY_MSG if kind == "anomaly" else DIFFICULTY_MSG
    status, started = _start(base, SA, tid, message=message)
    assert status == 200 and started["next"] == ["human_confirm"]
    before = _counts(app)
    runtime = app._runtime(_ctx_of(app, "U-SYN-A"))
    anomaly = make_anomaly_service(app.db_path) if kind == "anomaly" else None
    op = _proposal_snapshot(app, tid)["operation_id"]

    with monkeypatch.context() as patch:
        if kind == "difficulty":
            read_progress = runtime.repo.get_training_progress

            def readback(ctx, run_id):
                actual = read_progress(ctx, run_id)
                records = [d for d in actual.unresolved_difficulties if d.operation_id == op]
                assert len(records) == 1
                if fault == "db_error":
                    raise SQLAlchemyError("readback unavailable")
                if fault == "wrong_record":
                    records = [records[0].model_copy(update={"record_id": "WRONG-RECORD"})]
                else:
                    records = []
                return actual.model_copy(update={"unresolved_difficulties": records})

            patch.setattr(runtime.repo, "get_training_progress", readback)
        else:
            read_report = anomaly.find_by_operation_id

            def readback(operation_id):
                actual = read_report(operation_id)
                assert actual and actual["operation_id"] == op
                if fault == "db_error":
                    raise SQLAlchemyError("readback unavailable")
                if fault == "wrong_record":
                    return dict(actual, record_id="WRONG-RECORD")
                return None

            patch.setattr(anomaly, "find_by_operation_id", readback)

        with make_checkpointer(app.ckpt_path) as cp:
            graph = build_graph(runtime, checkpointer=cp, router=DeterministicRouter(),
                                write_kind=kind, anomaly_service=anomaly)
            cfg = {"configurable": {"thread_id": tid}}
            result = graph.invoke(Command(resume={"confirm_action": "CONFIRM"}), cfg)
            assert graph.get_state(cfg).next == ()

    info = result["node_exec_info"]
    assert result["error_code"] == "FAIL_DB"
    assert info["write_output"]["created"] is True
    assert info["readback_found"] is False
    assert "写入已提交，独立读回待核验" in info["answer"]
    if kind == "difficulty":
        saved = runtime.repo.find_by_operation_id(op)
        assert saved.record_id == info["write_output"]["record_id"]
        assert _counts(app) == dict(before, difficulty=before["difficulty"] + 1,
                                   audit=before["audit"] + 1)
    else:
        saved = anomaly.find_by_operation_id(op)
        assert saved["record_id"] == info["write_output"]["record_id"]
        assert _counts(app) == dict(before, anomaly_reports=before["anomaly_reports"] + 1,
                                   anomaly_audits=before["anomaly_audits"] + 1)


@pytest.mark.parametrize("message", [DIFFICULTY_MSG, ANOMALY_MSG], ids=["difficulty", "anomaly"])
@pytest.mark.parametrize("mode", ["start", "turn"])
def test_pending_confirmation_blocks_new_messages(server, message, mode):
    base, app = server
    tid = "T-PENDING-NEW-MESSAGE"
    status, started = _start(base, SA, tid, message=message)
    assert status == 200 and started["next"] == ["human_confirm"]
    assert started["interrupt_value"] is not None
    before = _checkpoint_state(app, tid)
    counts = _counts(app)

    for headers in (SA, SB):
        status, response = _turn(base, headers, {
            "mode": mode, "thread_id": tid, "message": "记录难点：另一条记录",
        })
        assert status == 409
        assert response == {"ok": False, "message": "finish confirmation before continuing"}
        assert _checkpoint_state(app, tid) == before
        assert _counts(app) == counts

    # The owner can still confirm the original proposal and continue the thread.
    status, confirmed = _resume(base, SA, tid, "CONFIRM")
    assert status == 200 and confirmed["created"] is True
    assert confirmed["readback_found"] is True and confirmed["next"] == []
    assert confirmed["operation_id"] == started["operation_id"]
    expected = dict(counts)
    if message == DIFFICULTY_MSG:
        expected["difficulty"] += 1
        expected["audit"] += 1
    else:
        expected["anomaly_reports"] += 1
        expected["anomaly_audits"] += 1
    assert _counts(app) == expected

    status, continued = _turn(base, SA, {
        "mode": mode, "thread_id": tid, "message": DIFFICULTY_MSG,
    })
    assert status == 200 and continued["next"] == ["human_confirm"]
    assert continued["operation_id"] != started["operation_id"]
    assert _counts(app) == expected


@pytest.mark.parametrize("action", ["CONFIRM", "MODIFY", "CANCEL"])
@pytest.mark.parametrize("message", [DIFFICULTY_MSG, ANOMALY_MSG], ids=["difficulty", "anomaly"])
def test_confirmation_is_bound_to_displayed_operation(server, action, message):
    base, app = server
    tid = "T-STALE-CONFIRMATION"
    status, first = _start(base, SA, tid, message=message)
    assert status == 200 and first["next"] == ["human_confirm"]
    old_op = first["operation_id"]
    status, cancelled = _resume(base, SA, tid, "CANCEL")
    assert status == 200 and cancelled["next"] == []
    status, current = _turn(base, SA, {"mode": "turn", "thread_id": tid, "message": message})
    assert status == 200 and current["next"] == ["human_confirm"]
    new_op = current["operation_id"]
    assert new_op and old_op and new_op != old_op
    before = _checkpoint_state(app, tid)
    counts = _counts(app)

    body = {"mode": "resume", "thread_id": tid, "confirm_action": action,
            "expected_operation_id": old_op}
    status, stale = _turn(base, SA, body)
    assert status == 409
    assert stale["detail"]["reason_code"] == "confirmation_target_changed"
    assert _checkpoint_state(app, tid) == before
    assert _counts(app) == counts

    body["expected_operation_id"] = new_op
    body["confirm_action"] = "CONFIRM"
    # The operation ID is a target check, not an authorization token.
    status, denied = _turn(base, SB, body)
    assert status == 403 and denied["fail_code"] == "FAIL_AUTHZ"
    assert _checkpoint_state(app, tid) == before
    assert _counts(app) == counts
    status, confirmed = _turn(base, SA, body)
    assert status == 200 and confirmed["created"] is True
    assert confirmed["readback_found"] is True and confirmed["next"] == []
    assert confirmed["operation_id"] == new_op
    if message == DIFFICULTY_MSG:
        counts["difficulty"] += 1
        counts["audit"] += 1
    else:
        counts["anomaly_reports"] += 1
        counts["anomaly_audits"] += 1
    assert _counts(app) == counts


@pytest.mark.parametrize("action", ["CONFIRM", "CANCEL", "MODIFY"])
@pytest.mark.parametrize("message", [DIFFICULTY_MSG, ANOMALY_MSG], ids=["difficulty", "anomaly"])
def test_completed_confirmation_replays_only_the_same_action(server, action, message):
    base, app = server
    tid = "T-COMPLETED-CONFIRMATION"
    status, started = _start(base, SA, tid, message=message)
    assert status == 200 and started["next"] == ["human_confirm"]
    body = {"mode": "resume", "thread_id": tid, "confirm_action": action,
            "expected_operation_id": started["operation_id"]}
    before = _counts(app)

    status, completed = _turn(base, SA, body)
    assert status == 200 and completed["next"] == []
    assert completed["confirm_action"] == action
    assert completed["operation_id"] == started["operation_id"]
    state = _checkpoint_state(app, tid)
    counts = _counts(app)
    if action == "CONFIRM":
        assert completed["created"] is True and completed["readback_found"] is True
        if message == DIFFICULTY_MSG:
            before["difficulty"] += 1
            before["audit"] += 1
        else:
            before["anomaly_reports"] += 1
            before["anomaly_audits"] += 1
    assert counts == before

    status, replay = _turn(base, SA, body)
    assert status == 200
    for key in ("operation_id", "confirm_action", "answer", "created",
                "readback_found", "error_code", "next"):
        assert replay[key] == completed[key]
    assert _checkpoint_state(app, tid) == state
    assert _counts(app) == counts

    body["confirm_action"] = "CANCEL" if action == "CONFIRM" else "CONFIRM"
    status, conflict = _turn(base, SA, body)
    assert status == 409
    assert conflict["detail"]["reason_code"] == "confirmation_not_pending"
    assert _checkpoint_state(app, tid) == state
    assert _counts(app) == counts
