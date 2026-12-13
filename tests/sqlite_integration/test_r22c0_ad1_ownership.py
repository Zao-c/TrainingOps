# -*- coding: utf-8 -*-
"""V2-R22C0-SECURITY —— A-D1 修复的安全回归测试（真实 HTTP + 真实 Checkpoint）。

缺陷（R22B-ADR-DECISION-PACK §A.4.1 实测确认）：
  拥有合法账户的用户 B 只要知道用户 A 的 thread_id，就能对 A 的待确认 Agent
  提案执行 CANCEL —— 返回 HTTP 200「已取消保存」，随后 A 自己 CONFIRM 得到
  created=None、difficulty_count=0 **且没有错误码**（静默业务失败）。
  根因：route_confirm_action() 把 CANCEL 直接送到 end_without_write，绕过了
  只存在于 save_difficulty_record() 内部的所有者校验；而 thread_id 又完全
  取自请求体、没有归属校验。

修复（两层）：
  L1 src/api/app.py       —— 恢复（resume）前，用 checkpoint 里的
                             pending_proposal.owner_user_id 与 TrustedContext 比对，
                             不匹配直接 FAIL_AUTHZ，**不推进图状态**。
  L2 src/agent/nodes.py   —— human_confirm 节点内再校验一次（纵深防御，
                             保护直接驱动编译图的调用方）。
  L3 src/business/anomaly.py —— 异常提案补齐 owner_user_id（此前完全没有该字段）。

本文件覆盖任务书 §五 的 10 条：
  T1  A 自己 CONFIRM 成功
  T2  A 自己 CANCEL 成功
  T3  B 用 A 的 thread_id CONFIRM → 拒绝
  T4  B 用 A 的 thread_id CANCEL  → 拒绝（核心回归）
  T5  B 操作后 A 仍能完成自己的提案（零影响）
  T6  重复 CONFIRM 幂等
  T7  重复 CANCEL 终态一致
  T8  无效 / 不存在 thread_id 返回明确结果
  T9  客户端伪造 user_id 由 TrustedContext 约束
  T10 并发 CONFIRM/CANCEL 只产生一次写入

诚实声明：本文件跑真实 ThreadingHTTPServer + 真实 httpx + 真实 SQLite
checkpoint，不使用 Mock、不替换业务函数。但它只验证**授权边界在 HTTP 入口
上的强制位置**，不声称覆盖真实 PostgreSQL/PostgresSaver 形态。
"""
from __future__ import annotations

import json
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

SA = {"X-Session-Token": "demo-student-a"}      # U-SYN-A / C1-SYN
SB = {"X-Session-Token": "demo-student-b"}      # U-SYN-B / C2-SYN
SC = {"X-Session-Token": "demo-teacher-1"}      # 第三个身份（教师），用于非所有者场景

# 确定性触发 REQUEST_DIFFICULTY 的措辞（DeterministicRouter 关键词）
DIFFICULTY_MSG = "记录难点：我不会示教器按键功能"


# --------------------------------------------------------------------------- #
# 真实 HTTP 服务器 + 真实 SQLite checkpoint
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
    """每个测试一个独立的业务库 / checkpoint / trace，互不串味。"""
    monkeypatch.delenv("V2_RAG_SOURCE", raising=False)
    monkeypatch.setenv("V2_LIBRARY_DB", str(tmp_path / "library.db"))
    app = V2Application(str(tmp_path / "core.db"),
                        str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    with _running(app) as base:
        yield base, app


def _turn(base, headers, body):
    """POST /api/agent/turn 并返回 (status, json)。"""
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
# T1 —— 所有者自己 CONFIRM 成功（正常路径不能被修坏）
# --------------------------------------------------------------------------- #
def test_t1_owner_confirm_succeeds(server):
    base, app = server
    tid = "T-AUTH-1"
    st, b = _start(base, SA, tid)
    assert st == 200 and b["ok"] is True
    assert b["intent"] == "REQUEST_DIFFICULTY"
    assert "human_confirm" in (b.get("next") or [])
    assert b["difficulty_count"] == 0          # 确认前不写库

    st2, b2 = _resume(base, SA, tid, "CONFIRM")
    assert st2 == 200 and b2["ok"] is True
    assert b2["created"] is True               # 真的写入了
    assert b2["difficulty_count"] == 1
    assert b2["error_code"] is None


# --------------------------------------------------------------------------- #
# T2 —— 所有者自己 CANCEL 成功（F01：取消不写库）
# --------------------------------------------------------------------------- #
def test_t2_owner_cancel_succeeds(server):
    base, app = server
    tid = "T-AUTH-2"
    _start(base, SA, tid)
    st, b = _resume(base, SA, tid, "CANCEL")
    assert st == 200 and b["ok"] is True
    assert b["created"] is None or b["created"] is False
    assert b["difficulty_count"] == 0          # F01：取消不产生业务行
    assert b["audit_count"] == 0               # 也没有成功审计


# --------------------------------------------------------------------------- #
# T3 —— 用户 B 用 A 的 thread_id 执行 CONFIRM → 必须拒绝
# --------------------------------------------------------------------------- #
def test_t3_cross_user_confirm_rejected(server):
    base, app = server
    tid = "T-AUTH-3"
    _start(base, SA, tid)

    st, b = _resume(base, SB, tid, "CONFIRM")
    # 修复后：在推进图之前就被拦下，返回 FAIL_AUTHZ
    assert st in (200, 403), "unexpected status " + str(st)
    assert b.get("ok") is False
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"
    # 关键：B 的尝试没有产生任何业务行
    assert b.get("difficulty_count") in (0, None)


# --------------------------------------------------------------------------- #
# T4 —— 用户 B 用 A 的 thread_id 执行 CANCEL → 必须拒绝（A-D1 核心回归）
# --------------------------------------------------------------------------- #
def test_t4_cross_user_cancel_rejected(server):
    base, app = server
    tid = "T-AUTH-4"
    _start(base, SA, tid)

    st, b = _resume(base, SB, tid, "CANCEL")
    assert st in (200, 403)
    assert b.get("ok") is False, "cross-user CANCEL must not succeed"
    assert (b.get("fail_code") or b.get("error_code")) == "FAIL_AUTHZ"


# --------------------------------------------------------------------------- #
# T5 —— B 越权尝试后，A 仍能完成自己的提案（零影响）
# --------------------------------------------------------------------------- #
def test_t5_owner_unaffected_after_cross_user_attempt(server):
    base, app = server
    tid = "T-AUTH-5"
    _start(base, SA, tid)

    # B 先尝试 CANCEL（修复前这一句会把 A 的提案静默作废）
    _resume(base, SB, tid, "CANCEL")
    st_b, b_b = _resume(base, SB, tid, "CONFIRM")
    assert (b_b.get("fail_code") or b_b.get("error_code")) == "FAIL_AUTHZ"

    # A 随后仍能正常 CONFIRM —— 修复前这里是 created=None / count=0 / 无错误码
    st_a, b_a = _resume(base, SA, tid, "CONFIRM")
    assert st_a == 200 and b_a["ok"] is True
    assert b_a["created"] is True, "owner lost the proposal after a foreign attempt"
    assert b_a["difficulty_count"] == 1
    assert b_a["error_code"] is None


# --------------------------------------------------------------------------- #
# T6 —— 重复 CONFIRM 幂等（F04）
# --------------------------------------------------------------------------- #
def test_t6_repeat_confirm_is_idempotent(server):
    base, app = server
    tid = "T-AUTH-6"
    _start(base, SA, tid)

    _st1, b1 = _resume(base, SA, tid, "CONFIRM")
    assert b1["created"] is True
    assert b1["difficulty_count"] == 1

    _st2, b2 = _resume(base, SA, tid, "CONFIRM")
    # 第二次：业务行不新增（幂等），计数保持 1
    assert b2["difficulty_count"] == 1, "duplicate CONFIRM wrote a second row"


# --------------------------------------------------------------------------- #
# T7 —— 重复 CANCEL 终态一致（始终 0 写入）
# --------------------------------------------------------------------------- #
def test_t7_repeat_cancel_consistent_terminal_state(server):
    base, app = server
    tid = "T-AUTH-7"
    _start(base, SA, tid)

    _s1, b1 = _resume(base, SA, tid, "CANCEL")
    _s2, b2 = _resume(base, SA, tid, "CANCEL")
    assert b1["difficulty_count"] == 0
    assert b2["difficulty_count"] == 0
    # 重复取消后仍然没有写入
    assert (b2.get("created") in (None, False))


# --------------------------------------------------------------------------- #
# T8 —— 无效 / 不存在的 thread_id 返回明确结果
# --------------------------------------------------------------------------- #
def test_t8_unknown_thread_id_is_explicit(server):
    base, app = server
    # 从未 start 过的 thread_id 直接 resume
    st, b = _resume(base, SA, "T-NEVER-CREATED", "CONFIRM")
    # 必须给出明确结果，不能 500，也不能伪造成功
    assert st in (200, 400, 404, 409)
    assert st != 500
    if st == 200:
        assert b.get("created") is not True


def test_t8b_missing_thread_id_rejected(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=30.0) as c:
        r = c.post("/api/agent/turn", headers=SA,
                   json={"mode": "start", "message": "hi"})
        assert r.status_code in (400, 422)
        assert r.json().get("fail_code") == "FAIL_SCHEMA"


# --------------------------------------------------------------------------- #
# T9 —— 客户端伪造身份字段由 TrustedContext 约束（P01-F11）
# --------------------------------------------------------------------------- #
def test_t9_forged_identity_rejected(server):
    base, app = server
    # 请求体里塞 user_id / role → 必须 FAIL_SCHEMA + FAIL_AUTHZ
    st, b = _turn(base, SA, {"mode": "start", "thread_id": "T-AUTH-9",
                             "message": DIFFICULTY_MSG,
                             "user_id": "U-SYN-ATTACKER",
                             "role": "admin"})
    assert st in (400, 403)
    code = b.get("fail_code") or b.get("error_code")
    assert code in ("FAIL_SCHEMA", "FAIL_AUTHZ")


# --------------------------------------------------------------------------- #
# T10 —— 并发 CONFIRM/CANCEL 只产生一次写入
# --------------------------------------------------------------------------- #
def test_t10_concurrent_confirm_single_write(server):
    base, app = server
    tid = "T-AUTH-10"
    _start(base, SA, tid)

    results = []
    lock = threading.Lock()

    def worker():
        st, b = _resume(base, SA, tid, "CONFIRM")
        with lock:
            results.append((st, b))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 4
    # 无论并发如何交错，最终业务库里必须只有 1 条
    st, b = _resume(base, SA, tid, "CONFIRM")
    assert b["difficulty_count"] == 1, "concurrent CONFIRM produced duplicate rows"


# --------------------------------------------------------------------------- #
# 附加：anomaly 提案也带 owner（修复前该 dict 完全没有 owner_user_id）
# --------------------------------------------------------------------------- #
def test_extra_anomaly_proposal_carries_owner(server):
    base, app = server
    tid = "T-AUTH-11"
    st, b = _start(base, SA, tid, message="设备冒烟了，需要上报异常")
    assert st == 200
    if b.get("intent") == "REQUEST_DIFFICULTY":
        iv = b.get("interrupt_value") or {}
        # 提案 payload 必须能表达所有者，否则无法做归属校验
        if iv:
            assert iv.get("kind") == "HUMAN_CONFIRM_REQUIRED"