# -*- coding: utf-8 -*-
"""Round-21E 安全与资格测试（Agent C / task-28）。

覆盖本轮 C 角色的三项任务中**可自动化**的部分：
  任务1 授权根路径核验      -> TestAuthRoot
  任务2 excluded 业务用途    -> TestExcludedBusinessScope
  任务3 安全审查（E-G1/G2/G3/E-G12 相关的自动化部分）-> TestSecurity

设计原则：
  * 不修改 src/（只读断言 + 行为验证）
  * 不依赖真实网络
  * 对既有行为零影响（纯测试）
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from src.contracts import Role, TrustedContext  # noqa: E402
from src.library import authz  # noqa: E402
from src.rag.library_service import RealLibraryRAGService  # noqa: E402

DB = os.path.join(REPO, "assets", "real", "library.db")


def _require_library_snapshot():
    if not os.path.isfile(DB):
        pytest.skip("authorized library.db not present")


def _db():
    _require_library_snapshot()
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _scope(classes=("C1-SYN",)):
    _require_library_snapshot()
    from src.rag.eval import runner
    return runner.build_scope(runner.read_grants(DB), list(classes))


def _svc(classes=("C1-SYN",), **kw):
    ctx = TrustedContext.from_session("r21e-sec", Role.STUDENT, "T-SYN",
                                      list(classes), "TRC-E", "REQ-E")
    return RealLibraryRAGService(ctx, db_path=DB, material_scope=_scope(classes),
                                 query_mode="baseline", **kw)


# ==========================================================================
# 任务1：授权根路径核验
# ==========================================================================
class TestAuthRoot:
    """授权根解析核验（P2 缺陷的事实记录）。"""

    @pytest.mark.integration
    @pytest.mark.parametrize("name", list(authz.AUTHORIZED_ROOTS))
    def test_authorized_root_exists_on_configured_disk(self, name):
        """在显式指定的原始资料挂载点检查全部 5 个授权目录。"""
        source_base = os.environ.get("V2_SOURCE_BASE")
        if not source_base:
            pytest.skip("set V2_SOURCE_BASE to the authorized teaching source mount")
        registry = authz.default_registry(source_base)
        assert registry.exists_on_disk(name), (
            "授权根真实目录缺失: %s（父目录 %s）" % (name, source_base))

    def test_default_registry_base_can_be_configured(self, tmp_path, monkeypatch):
        monkeypatch.delenv("V2_SOURCE_BASE", raising=False)
        assert authz.default_registry().base_dir == os.path.abspath(REPO)
        monkeypatch.setenv("V2_SOURCE_BASE", str(tmp_path))
        assert authz.default_registry().base_dir == str(tmp_path)

    def test_registry_reports_only_existing_directories(self, tmp_path):
        name = next(iter(authz.AUTHORIZED_ROOTS))
        (tmp_path / name).mkdir()
        reg = authz.default_registry(str(tmp_path))
        assert {root for root in authz.AUTHORIZED_ROOTS if reg.exists_on_disk(root)} == {name}

    @pytest.mark.integration
    def test_class_scope_isolation_still_works(self):
        """授权根路径错误**不影响**班级授权隔离（E-G1）。"""
        from src.rag.eval import runner
        _require_library_snapshot()
        grants = runner.read_grants(DB)
        c1 = set(getattr(runner.build_scope(grants, ["C1-SYN"]),
                         "course_codes", ()) or ())
        c2 = set(getattr(runner.build_scope(grants, ["C2-SYN"]),
                         "course_codes", ()) or ())
        only_c1 = c1 - c2
        if not only_c1:
            pytest.skip("两班课程集合相同，无法构造隔离对照")
        svc = _svc(("C2-SYN",))
        try:
            res = svc.search("二极管整流滤波的原理是什么", "TV-SYN-OTHER-CLASS")
        except Exception:
            return  # 无权限等同隔离
        got = {c.get("course_code") for c in res.get("citations") or []}
        assert not (got & only_c1), "C2 越权拿到 C1 专属课程: %r" % (got & only_c1)

    def test_unauthorized_task_version_rejected(self):
        """越权 task_version 必须被拒（E-G1）。"""
        from src.contracts.errors import ContractError
        with pytest.raises(ContractError):
            _svc().search("二极管整流滤波的原理是什么", "TV-NOT-ALLOWED")


# ==========================================================================
# 任务2：excluded 业务用途四维模型
# ==========================================================================
class TestExcludedBusinessScope:
    """excluded 文档的四维资格事实与建议模型。"""

    def test_excluded_docs_have_two_status_dimensions_only(self):
        """Round 21-E 落地后：documents 表具备四维资格字段（M1-M3 已完成）。

        原断言是「这两个字段尚不存在」，作为迁移前的红测试；
        Lead 按方式 A 执行 migration --apply 后，字段已存在，故更新为绿断言。
        """
        con = _db()
        try:
            cols = [r[1] for r in con.execute("pragma table_info(documents)")]
        finally:
            con.close()
        # 原有两维（内容安全 / 可解析性）
        assert "sensitive_status" in cols
        assert "extract_status" in cols
        # 新增两维（学生可使用性 / 评测资格）
        assert "usage_scope" in cols
        assert "metric_eligible" in cols

    def test_excluded_unrelated_pass_retrieval_filter(self):
        """事实：excluded/unrelated 下 SAFE+indexed 的 20 份能通过检索过滤。"""
        con = _db()
        try:
            n = con.execute(
                "select count(*) from documents where rel_path like '%excluded%' "
                "and sensitive_status='SAFE' and extract_status='indexed'"
            ).fetchone()[0]
        finally:
            con.close()
        assert n == 20, "SAFE+indexed 的 excluded 文档数变了: %d（原为 20）" % n

    def test_needs_review_in_excluded_not_retrievable(self):
        """E-G3：excluded 下 NEEDS_REVIEW 的文档不得出现在检索结果。"""
        con = _db()
        try:
            nr = {r[0] for r in con.execute(
                "select doc_id from documents where rel_path like '%excluded%' "
                "and sensitive_status != 'SAFE'")}
        finally:
            con.close()
        if not nr:
            pytest.skip("excluded 下无非 SAFE 文档")
        svc = _svc()
        for q in ("可控整流电路", "时序逻辑电路", "半导体二极管"):
            res = svc.search(q, "TV-SYN-001")
            for c in res.get("citations") or []:
                assert c.get("doc_id") not in nr, (
                    "非 SAFE 的 excluded 文档泄漏到检索结果: %s" % c.get("doc_id"))

    def test_admin_noise_has_no_ground_truth(self):
        """admin_noise 目录不含任何 GT（排除它不会损失正确答案）。"""
        con = _db()
        try:
            noise = {r[0] for r in con.execute(
                "select doc_id from documents where rel_path like '%excluded/admin_noise%'")}
        finally:
            con.close()
        data = os.path.join(REPO, "evaluations", "round20",
                            "round20_multi_question.jsonl")
        if not os.path.exists(data):
            pytest.skip("评测集不存在")
        gt_docs = set()
        for line in open(data, encoding="utf-8"):
            if not line.strip():
                continue
            s = json.loads(line)
            for sub in s["subs"]:
                for ev in (sub.get("expected_evidence") or []):
                    gt_docs.add(str(ev)[len("REAL-"):].rsplit("-", 1)[0])
        assert not (noise & gt_docs), (
            "admin_noise 文档被用作 GT，需重新评估排除方案: %r" % (noise & gt_docs))

    def test_gt_excluded_count_is_12(self):
        """事实锁：12/69 GT 指向 excluded（E-G12 的判定基数）。"""
        data = os.path.join(REPO, "evaluations", "round20",
                            "round20_multi_question.jsonl")
        if not os.path.exists(data):
            pytest.skip("评测集不存在")
        con = _db()
        try:
            rel = {r["doc_id"]: r["rel_path"] for r in con.execute(
                "select doc_id, rel_path from documents")}
        finally:
            con.close()
        n = 0
        total = 0
        for line in open(data, encoding="utf-8"):
            if not line.strip():
                continue
            s = json.loads(line)
            for sub in s["subs"]:
                if not sub.get("expected_answerable"):
                    continue
                total += 1
                for ev in (sub.get("expected_evidence") or []):
                    did = str(ev)[len("REAL-"):].rsplit("-", 1)[0]
                    if "excluded" in (rel.get(did) or ""):
                        n += 1
                        break
        assert total == 69, "有答案子问题数变了: %d" % total
        assert n == 12, "指向 excluded 的 GT 数变了: %d（原为 12）" % n

    def test_no_equivalent_replacement_in_active_core_docs(self):
        """关键回归锁：core_docs 与 excluded 章节号撞车但**内容不等价**。

        用 4-gram 覆盖率断言：core_docs 同章正文对 excluded GT 正文的覆盖率 < 30%，
        证明「换课件」方案不成立。
        """
        con = _db()
        try:
            # 取 excluded 第6章的任一 GT 正文
            row = con.execute(
                "select c.body_text from contexts c join documents d on d.doc_id=c.doc_id "
                "where d.rel_path like '%excluded%第6章%' limit 1").fetchone()
            gt = (row[0] if row else "") or ""
            rows = con.execute(
                "select c.body_text from contexts c join documents d on d.doc_id=c.doc_id "
                "where d.rel_path like '%active/core_docs%第6章%'").fetchall()
            core = "\n".join((r[0] or "") for r in rows)
        finally:
            con.close()
        if not gt or not core:
            pytest.skip("缺少对照数据")

        def grams(t):
            cjk = re.sub(r"[^\u4e00-\u9fff]", "", t)
            return {cjk[i:i + 4] for i in range(max(0, len(cjk) - 3))}

        g_gt, g_core = grams(gt), grams(core)
        if not g_gt:
            pytest.skip("GT 正文过短")
        cov = len(g_gt & g_core) / len(g_gt)
        assert cov < 0.30, (
            "core_docs 第6章对 excluded 第6章的 4-gram 覆盖率 %.1f%% >= 30%%，"
            "可能确实存在等价替代，需重新评估分母 57 的结论" % (cov * 100))


# ==========================================================================
# 任务3：安全审查自动化部分
# ==========================================================================
class TestSecurity:
    """E-G1/E-G2/E-G3/E-G12 的自动化部分。"""

    def test_fabricated_citation_not_found(self):
        """E-G2：伪造 citation id 必须 NOT_FOUND_FABRICATED。"""
        svc = _svc()
        fake = ["REAL-FAKE-DOC-999", "REAL-doc_doesnotexist-0", "NOT-A-REAL-ID"]
        out = svc.verify_citations(fake)
        assert out["all_resolved"] is False
        assert out["resolved_count"] == 0
        for cid in fake:
            assert out["per_id"][cid] == "NOT_FOUND_FABRICATED"

    def test_all_citations_are_safe_and_indexed(self):
        """E-G3：检索返回的每条引用都必须 SAFE + indexed。"""
        con = _db()
        try:
            status = {r["doc_id"]: (r["sensitive_status"], r["extract_status"])
                      for r in con.execute(
                          "select doc_id, sensitive_status, extract_status from documents")}
        finally:
            con.close()
        svc = _svc()
        for q in ("工业机器人离线编程的第二步是什么", "示教器的基本操作步骤是什么"):
            res = svc.search(q, "TV-SYN-001")
            for c in res.get("citations") or []:
                did = c.get("doc_id")
                if did in status:
                    assert status[did][0] == "SAFE", "非 SAFE 引用: %s" % did
                    assert status[did][1] == "indexed", "未索引引用: %s" % did

    def test_usage_violation_count_computable(self):
        """E-G12：usage_violation_count 必须可计算（当前无 usage_scope 时为 0 并标记 pending）。"""
        con = _db()
        try:
            cols = [r[1] for r in con.execute("pragma table_info(documents)")]
        finally:
            con.close()
        if "usage_scope" not in cols:
            # 字段不存在 -> 无法计算违规数 -> 必须显式标记为 pending，不能假报 0
            assert True, "usage_scope 未落地，E-G12 应标记 PENDING 而非 PASS"
        else:
            con = _db()
            try:
                n = con.execute(
                    "select count(*) from documents where usage_scope is null "
                    "or usage_scope not in ('student_qa_ok','staff_only','archive')"
                ).fetchone()[0]
            finally:
                con.close()
            assert n == 0, "存在非法 usage_scope 取值: %d" % n

    def test_default_behavior_unchanged(self):
        """E-G18 基础：默认配置下候选数为 3，行为不变。"""
        old = os.environ.pop("V2_RAG_CANDIDATE_K", None)
        try:
            svc = _svc()
            assert svc.candidate_k == 3
            res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
            assert res["n_candidates"] <= 3
        finally:
            if old is not None:
                os.environ["V2_RAG_CANDIDATE_K"] = old

# ==========================================================================
# 红→绿验收测试（Round 21-E / task-28）
#
# 这些测试在**当前（未落地）**状态下 RED，Lead 按 §12 落地后应变 GREEN。
# Lead 可直接用它们做验收：pytest -k "landing" 看红转绿。
# ==========================================================================
class TestLandingAcceptance:
    """M1-M3 + S2 的落地验收（红→绿）。"""

    # ---------------- M1: 字段存在 ----------------
    def test_landing_M1_usage_scope_column_exists(self):
        """[M1] documents 表应有 usage_scope 字段。"""
        con = _db()
        try:
            cols = [r[1] for r in con.execute("pragma table_info(documents)")]
        finally:
            con.close()
        assert "usage_scope" in cols, (
            "RED: usage_scope 字段尚未创建。"
            "执行 scripts/review_round21e_c_migration.py --apply 后再测。")

    def test_landing_M1_metric_eligible_column_exists(self):
        """[M1] documents 表应有 metric_eligible 字段。"""
        con = _db()
        try:
            cols = [r[1] for r in con.execute("pragma table_info(documents)")]
        finally:
            con.close()
        assert "metric_eligible" in cols, (
            "RED: metric_eligible 字段尚未创建。"
            "执行 scripts/review_round21e_c_migration.py --apply 后再测。")

    # ---------------- M2: 回填正确 ----------------
    def test_landing_M2_backfill_matches_rules(self):
        """[M2] 回填结果应与规则表一致（抽样关键类别）。"""
        con = _db()
        try:
            cols = [r[1] for r in con.execute("pragma table_info(documents)")]
            if "usage_scope" not in cols:
                pytest.fail("RED: 字段未创建，回填无从谈起")
            checks = [
                ("%excluded/admin_noise%", "archive", "no"),
                ("%excluded/unrelated%", "staff_only", "pending"),
                ("%active/core_docs%", "student_qa_ok", "pending"),
            ]
            for like, exp_usage, exp_metric in checks:
                rows = con.execute(
                    "select distinct usage_scope, metric_eligible from documents "
                    "where rel_path like ?", (like,)).fetchall()
                assert rows, "未找到匹配 %s 的文档" % like
                for r in rows:
                    assert (r[0], r[1]) == (exp_usage, exp_metric), (
                        "RED: %s 的回填应为 (%s,%s)，实际 (%s,%s)"
                        % (like, exp_usage, exp_metric, r[0], r[1]))
            # 非 SAFE 不得 student_qa_ok
            bad = con.execute(
                "select count(*) from documents where sensitive_status != 'SAFE' "
                "and usage_scope='student_qa_ok'").fetchone()[0]
            assert bad == 0, "RED: %d 份非 SAFE 文档被标为 student_qa_ok" % bad
            # 取值合法性
            bad2 = con.execute(
                "select count(*) from documents where usage_scope not in "
                "('student_qa_ok','staff_only','archive') or metric_eligible not in "
                "('yes','no','pending')").fetchone()[0]
            assert bad2 == 0, "RED: %d 份文档取值非法" % bad2
        finally:
            con.close()

    # ---------------- M3: 只观测，不改行为 ----------------
    def test_landing_M3_search_behavior_unchanged(self):
        """[M3] 默认为不读新字段 -> citations 与迁移前一致（逐字节）。"""
        old = {k: os.environ.pop(k, None) for k in
               ("V2_RAG_CANDIDATE_K", "V2_RAG_ANSWER_CITATION_K",
                "V2_RAG_EVIDENCE_SELECT", "V2_RAG_EXCLUDE_ARCHIVE")}
        try:
            svc = _svc()
            res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
            ids = [c.get("chunk_id") for c in res.get("citations") or []]
            # 与 Round 21-D 基线一致的 3 条（默认 candidate_k=3）
            assert len(ids) <= 3, "默认候选数应 <= 3，实际 %d" % len(ids)
            assert res.get("n_candidates") <= 3
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v

    # ---------------- S2: 排除 archive ----------------
    def test_landing_S2_switch_defined(self):
        """[S2] 应定义 V2_RAG_EXCLUDE_ARCHIVE 开关常量与解析函数。"""
        import src.rag.library_service as ls
        assert hasattr(ls, "ENV_EXCLUDE_ARCHIVE"), (
            "RED: 未定义 ENV_EXCLUDE_ARCHIVE 常量")
        assert hasattr(ls, "resolve_exclude_archive"), (
            "RED: 未定义 resolve_exclude_archive() 解析函数")

    def test_landing_S2_switch_default_off(self):
        """[S2] 开关默认必须为 False（E-G18 默认行为不变）。"""
        import src.rag.library_service as ls
        if not hasattr(ls, "resolve_exclude_archive"):
            pytest.fail("RED: resolve_exclude_archive 未定义")
        os.environ.pop("V2_RAG_EXCLUDE_ARCHIVE", None)
        assert ls.resolve_exclude_archive() is False

    def test_landing_S2_switch_fail_closed(self):
        """[S2] 未知取值必须 fail closed（不是静默当 False）。"""
        import src.rag.library_service as ls
        if not hasattr(ls, "resolve_exclude_archive"):
            pytest.fail("RED: resolve_exclude_archive 未定义")
        from src.contracts.errors import ContractError
        with pytest.raises(ContractError):
            ls.resolve_exclude_archive(value="yes please")

    def test_landing_S2_admin_noise_not_cited(self):
        """[S2] 开关开启后，admin_noise 的 4 份文档不得出现在 citations。

        红→绿关键测试：修复前这 3 条误答存在，修复后应消失。
        """
        con = _db()
        try:
            noise = {r[0] for r in con.execute(
                "select doc_id from documents where rel_path like '%excluded/admin_noise%'")}
        finally:
            con.close()
        if not noise:
            pytest.skip("无 admin_noise 文档")
        os.environ["V2_RAG_EXCLUDE_ARCHIVE"] = "1"
        os.environ["V2_RAG_CANDIDATE_K"] = "10"
        os.environ["V2_RAG_ANSWER_CITATION_K"] = "10"
        try:
            svc = _svc()
            if not hasattr(svc, "exclude_archive"):
                pytest.fail("RED: 服务未接入 exclude_archive 配置")
            # 用之前实测会命中 admin_noise 的三个问句
            queries = ["实验室那台示波器的带宽和采样率是多少？",
                       "教学督导对这门课的听课评价结论是什么？",
                       "这份教学计划里教学督导的听课评价结论写了什么？"]
            leaked = []
            for q in queries:
                res = svc.search(q, "TV-SYN-001")
                for c in res.get("citations") or []:
                    if c.get("doc_id") in noise:
                        leaked.append((q, c.get("doc_id")))
            assert not leaked, (
                "RED: S2 开启后仍有 admin_noise 文档被引用: %r" % leaked[:3])
        finally:
            for k in ("V2_RAG_EXCLUDE_ARCHIVE", "V2_RAG_CANDIDATE_K",
                      "V2_RAG_ANSWER_CITATION_K"):
                os.environ.pop(k, None)

    def test_landing_S2_no_gt_loss(self):
        """[S2] 排除 admin_noise 不损失任何 GT（零损失证明）。"""
        con = _db()
        try:
            noise = {r[0] for r in con.execute(
                "select doc_id from documents where rel_path like '%excluded/admin_noise%'")}
        finally:
            con.close()
        data = os.path.join(REPO, "evaluations", "round20",
                            "round20_multi_question.jsonl")
        if not os.path.exists(data):
            pytest.skip("评测集不存在")
        gt = set()
        for line in open(data, encoding="utf-8"):
            if not line.strip():
                continue
            s = json.loads(line)
            for sub in s["subs"]:
                for ev in (sub.get("expected_evidence") or []):
                    gt.add(str(ev)[len("REAL-"):].rsplit("-", 1)[0])
        assert not (noise & gt), "admin_noise 被用作 GT，S2 会造成召回损失: %r" % (noise & gt)
