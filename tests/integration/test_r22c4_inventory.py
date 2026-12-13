# -*- coding: utf-8 -*-
"""R22C4 / A —— 生产盘点脚本的口径验证（用真实 PostgreSQL 造四种历史形态）。

这个文件不测业务功能，测的是**盘点结论本身是否可信**：

    * 候选 thread 的枚举会不会漏？（R22C4 实测：只用 checkpoint_writes 会漏）
    * 新/旧格式、归属四级、可恢复与否，分类口径是否互斥且完备？
    * 已完成的提案会不会被误算成"需要重新发起"？

做法：在固定库上构造四种真实形态（新格式、旧格式可证、旧格式不可证、已完成），
再跑盘点脚本，逐项断言分类数字。
"""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from tests.integration import pg_isolation as ISO
from tests.integration.pg_fixed import fixed_dsn, requires_fixed_pg

pytestmark = [pytest.mark.integration, requires_fixed_pg]


def _app(tmp_path):
    from src.api.app import V2Application
    return V2Application(fixed_dsn("core"), fixed_dsn("ckpt"),
                         str(tmp_path / "trace.jsonl"))


def _ctx():
    from src.api.app import DEMO_SESSIONS
    from src.contracts import TrustedContext
    info = DEMO_SESSIONS["demo-student-a"]
    return TrustedContext.from_session(info["user_id"], info["role"], "TENANT-SYN",
                                       info["class_scope_ids"], "t", "r")


def _count_rows(dsn, table):
    """只读统计某表行数（用于"确实写入了"这类事实断言）。"""
    import psycopg

    with psycopg.connect(ISO._plain(dsn), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("select count(*) from " + table)
            return int(cur.fetchone()[0])


def _put_raw_proposal(dsn, thread_id, proposal):
    """直接写入一个提案（模拟 C0 之前的历史 checkpoint，没有 writes 行）。"""
    from langgraph.checkpoint.base import empty_checkpoint
    from src.agent.checkpointer import make_checkpointer

    with make_checkpointer(dsn) as saver:
        ck = empty_checkpoint()
        ck["channel_values"] = {"pending_proposal": proposal,
                                "intent": "REQUEST_DIFFICULTY"}
        ck["channel_versions"] = {"pending_proposal": "1", "intent": "1"}
        saver.put({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
                  ck, {"source": "input", "step": -1, "writes": None, "parents": {}},
                  {"pending_proposal": "1", "intent": "1"})


def test_a01_inventory_enumeration_does_not_miss_threads(tmp_path):
    """候选枚举必须覆盖"没有 writes 行、只内联在 checkpoints 里"的历史 thread。

    R22C4 实测缺陷：第一版只用 checkpoint_writes 枚举，两条直接 put 进去的
    旧提案完全没被扫到——盘点数字偏小，而这正是最危险的一类（旧格式）。
    """
    from src.agent.checkpointer import make_checkpointer

    dsn = fixed_dsn("ckpt")
    tid_inline = ISO.new_thread_id("inline-only")
    tid_writes = ISO.new_thread_id("with-writes")
    try:
        _put_raw_proposal(dsn, tid_inline, {
            "proposal_id": "PR-inline01", "operation_id": "OP-INLINE01",
            "proposal_version": 1, "training_run_id": "TR-SYN-A",
            "normalized_summary": "inline", "evidence_refs": [],
            "task_version_id": "TV-SYN-001"})

        from tests.integration.test_r22c4_pg_harness import _start
        app = _app(tmp_path)
        try:
            _start(app, tid_writes)
        finally:
            from tests.integration.pg_fixed import _dispose
            _dispose(app)

        sys.path.insert(0, "scripts")
        from scripts.r22c4_production_inventory import _thread_ids_from_sql

        found = set(_thread_ids_from_sql(dsn))
        assert tid_inline in found, "inline-only thread was missed by enumeration"
        assert tid_writes in found, "thread with writes rows was missed"
    finally:
        ISO.purge_threads(dsn, [tid_inline, tid_writes], scope="a01")


def test_a02_classification_is_complete_and_exclusive(tmp_path):
    """四种真实形态 -> 四个互斥分类，且合计等于总量。"""
    dsn = fixed_dsn("ckpt")
    core = fixed_dsn("core")
    created = []
    try:
        # 1) 新格式（自带 owner），停在 human_confirm
        tid_new = ISO.new_thread_id("new-format")
        created.append(tid_new)
        app = _app(tmp_path)
        try:
            from tests.integration.test_r22c4_pg_harness import _start, _resume
            _start(app, tid_new)

            # 2) 已完成：start + CONFIRM
            tid_done = ISO.new_thread_id("done")
            created.append(tid_done)
            _start(app, tid_done)
            _resume(app, tid_done, "CONFIRM")
        finally:
            from tests.integration.pg_fixed import _dispose
            _dispose(app)

        # 3) 旧格式但归属可证（training_run 存在）
        tid_old_provable = ISO.new_thread_id("old-provable")
        created.append(tid_old_provable)
        _put_raw_proposal(dsn, tid_old_provable, {
            "proposal_id": "PR-oldprov01", "operation_id": "OP-OLDPROV01",
            "proposal_version": 1, "training_run_id": "TR-SYN-A",
            "normalized_summary": "old but provable", "evidence_refs": [],
            "task_version_id": "TV-SYN-001"})

        # 4) 旧格式且归属不可证（training_run 不存在）
        tid_unprovable = ISO.new_thread_id("unprovable")
        created.append(tid_unprovable)
        _put_raw_proposal(dsn, tid_unprovable, {
            "proposal_id": "PR-unprov01", "operation_id": "OP-UNPROV01",
            "proposal_version": 1, "training_run_id": "TR-DOES-NOT-EXIST",
            "normalized_summary": "unprovable", "evidence_refs": [],
            "task_version_id": "TV-SYN-001"})

        sys.path.insert(0, "scripts")
        from scripts.r22c4_production_inventory import scan

        # 固定库是复用的，别的用例可能留下提案。**不做全局增量断言**——
        # 基线扫描稍晚就会把本用例刚写的数据算进基线（R22C4 实测：恒为 1）。
        # 正确做法：只对本用例登记的 thread 判定（用脱敏指纹定位）。
        from scripts.r22c4_production_inventory import fingerprint, scan as _scan

        inv = _scan(dsn, core, fixed_dsn("biz"), allow_non_read_only=True,
                    include_details=True)
        d = inv.as_dict()
        c = d["classification"]

        assert inv.total == (c["already_committed"] + c["cancelled"]
                             + c["resumable"] + c["needs_restart"]), (
            "classification must be exhaustive and mutually exclusive")

        # 已完成的提案不会再出现在 details 里（details 只记录仍有提案的行），
        # 因此用"业务记录确实写入了"来证明它落库了。
        assert _count_rows(core, "difficulty_records") >= 1, (
            "CONFIRM must have written a difficulty record")

        mine = {fingerprint(tid): tid for tid in created}
        picked = [x for x in d["details"] if x["thread_fingerprint"] in mine]
        assert picked, "inventory returned no detail rows for this test's threads"

        by_class = {}
        for row in picked:
            by_class.setdefault(row["classification"], []).append(row)

        resumable = by_class.get("resumable", [])
        needs_restart = by_class.get("needs_restart", [])

        # 新格式一定可恢复。
        assert len(resumable) >= 1, (
            "new-format proposal must be resumable, got "
            + repr([(r["owner_evidence"], r["format"]) for r in picked]))
        assert {r["format"] for r in resumable} == {"new"}, (
            "only structurally complete (new-format) proposals can be resumable: "
            + repr([(r["owner_evidence"], r["format"]) for r in resumable]))

        # **关键契约**：旧格式即使归属可证明（business_run_owner），
        # 也因为缺 owner_user_id 而无法被 Proposal(**pending) 消费，
        # 所以仍然归入"需要重新发起"。这是 is_resumable/resumability_gap
        # 的真实语义（见 src/agent/proposal_ownership.py 的注释），
        # 不是缺陷。这里把它钉成断言，防止有人把它"修"成可恢复。
        legacy_rows = [r for r in picked if r["format"] == "legacy"]
        assert legacy_rows, "legacy proposals must appear in details"
        for row in legacy_rows:
            assert row["classification"] == "needs_restart", (
                "legacy proposal without owner_user_id must need restart: " + repr(row))
            assert row["structure_gap"] == "owner_user_id", (
                "the gap must be pinned to owner_user_id: " + repr(row))

        # 归属证据的多样性：旧格式可证的一条应体现为 business_run_owner
        evidences = {r["owner_evidence"] for r in picked}
        assert "proposal_owner" in evidences, evidences
        assert "business_run_owner" in evidences, (
            "old-format proposal with an existing training_run must show "
            "business_run_owner evidence: " + repr(evidences))
        assert "unproven" in evidences, evidences
        assert len(needs_restart) >= 2, (
            "legacy-unprovable + legacy-structurally-gap must both need restart")
    finally:
        ISO.purge_threads(dsn, created, scope="a02")


def test_a03_read_only_gate_warns_instead_of_silently_scanning():
    """非只读连接必须明确告警并中止，不能"照样扫完当作审计结论"。"""
    sys.path.insert(0, "scripts")
    from scripts.r22c4_production_inventory import scan

    inv = scan(fixed_dsn("ckpt"), allow_non_read_only=False)
    assert inv.errors, "non-read-only connection must produce an explicit error"
    assert "not read-only" in inv.errors[0].lower()
    assert inv.total == 0, "must not produce numbers without a read-only guarantee"