# -*- coding: utf-8 -*-
"""task-5 / C 独立评测集审查测试：答案泄漏 / 错误标注 / 授权口径 / 拒答能力。

不采信 B 的注释自述：每条样本都用 resolve_material_scope 实测身份 scope，
逐条 SQL 回查 expected_evidence 的 chunk 是否 SAFE+indexed 且 doc 在 scope 内，
并计算 query 与证据正文的最长公共子串（答案泄漏启发式）。

写作用域：仅本文件（tests/unit/test_rag_eval_audit.py）。
PG 集成 NOT PERFORMED（无 V2_PG_* DSN；严禁读凭据文件 / 改 pg_hba.conf / 假 DSN）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import TrustedContext
from src.authz import resolve_material_scope
from src.persistence import (Base, init_db as init_biz_db, make_engine,
                             make_session_factory, seed_synthetic_p01)
from src.persistence.seed import SYN

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GOLDEN = os.path.join(REPO_ROOT, "evaluations", "phase-02", "rag_quality_golden.jsonl")
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


def _load():
    with open(GOLDEN, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def _lcs(a: str, b: str) -> int:
    """最长公共子串长度（答案泄漏启发式；不是语义判据，见报告口径说明）。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best


@pytest.fixture(scope="module")
def audit_session():
    engine = make_engine("sqlite:///:memory:")
    init_biz_db(engine, seed_synthetic_p01)
    s = make_session_factory(engine)()
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


@pytest.fixture(scope="module")
def real_con():
    path = Path(REAL_DB)
    if not path.is_file():
        pytest.skip("authorized library.db not present")
    con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


def _ctx(identity):
    return TrustedContext.from_session("U-EVAL-AUDIT", "student", SYN["tenant"],
                                       identity, "TRC-EVAL", "REQ-EVAL")


def _in_scope(scope, course_code, doc_id):
    return (course_code in scope.course_codes or doc_id in scope.doc_ids
            or doc_id in scope.shared_doc_ids)


# =========================================================================== #
# (1) 授权口径不自相矛盾：identity 解析出的 scope 要能覆盖样本 course_code，
#     且 evidence 的 doc 真的在该 scope 内（Lead 追加，用 resolve_material_scope 实测）
# =========================================================================== #
@pytest.mark.integration
def test_identity_course_combinations_resolve_into_the_same_scope(audit_session, real_con):
    samples = _load()
    for r in samples:
        scope = resolve_material_scope(audit_session, _ctx(r["identity"]))
        assert not scope.empty, "%s: identity %r 解析出空 scope（评测集授权口径矛盾）" % (
            r["id"], r["identity"])
        for cid in r.get("expected_evidence") or []:
            doc_id, unit = cid[len("REAL-"):].rsplit("-", 1)
            row = real_con.execute(
                "select d.course_code, d.sensitive_status, d.extract_status"
                " from documents d where d.doc_id=?", (doc_id,)).fetchone()
            assert row is not None, "%s: evidence %s 的 doc 不存在（错误标注）" % (r["id"], cid)
            assert _in_scope(scope, row["course_code"], doc_id), (
                "%s: evidence %s 的 doc(course=%s) 不在 identity=%r 解析的 scope 内"
                "（评测集授权口径自相矛盾 / 跨课程错误引用）"
                % (r["id"], cid, row["course_code"], r["identity"]))


@pytest.mark.integration
def test_expected_evidence_chunks_are_real_safe_indexed(real_con):
    """逐条 SQL 回查：doc_id+unit_index 真实存在、SAFE、indexed（错误标注审查）。"""
    for r in _load():
        for cid in r.get("expected_evidence") or []:
            assert cid.startswith("REAL-"), "%s: 非真实库 chunk id %r" % (r["id"], cid)
            doc_id, unit = cid[len("REAL-"):].rsplit("-", 1)
            row = real_con.execute(
                "select d.sensitive_status, d.extract_status, c.body_text"
                " from documents d join contexts c"
                " on c.doc_id=d.doc_id and c.unit_index=? where d.doc_id=?",
                (int(unit), doc_id)).fetchone()
            assert row is not None, "%s: %s 回查不到 contexts 行" % (r["id"], cid)
            assert row["sensitive_status"] == "SAFE", (
                "%s: %s 非 SAFE（%s）" % (r["id"], cid, row["sensitive_status"]))
            assert row["extract_status"] == "indexed", (
                "%s: %s 未 indexed（%s）" % (r["id"], cid, row["extract_status"]))


@pytest.mark.integration
def test_declared_course_code_matches_evidence_document(real_con):
    """样本声明的 course_code 必须等于 evidence 文档的真实 course_code。"""
    for r in _load():
        if not r.get("course_code") or not r.get("expected_evidence"):
            continue
        for cid in r["expected_evidence"]:
            doc_id, unit = cid[len("REAL-"):].rsplit("-", 1)
            actual = real_con.execute(
                "select course_code from documents where doc_id=?", (doc_id,)).fetchone()
            assert actual is not None
            assert actual["course_code"] == r["course_code"], (
                "%s: 声明 course_code=%s 但 evidence %s 真实为 %s（错误标注）"
                % (r["id"], r["course_code"], cid, actual["course_code"]))


# =========================================================================== #
# (2) 答案泄漏：query 不得直接抄预期证据正文
# =========================================================================== #
@pytest.mark.integration
def test_answer_leakage_is_bounded(real_con):
    """query 与 expected_evidence 正文的最长公共子串 >= 12 视为疑似抄答案。

    说明（诚实口径）：中文专业课的**术语本身**（如「基尔霍夫电流定律」7 字、
    「示教器急停」4 字）必然出现在 query 里，LCS 命中不等于抄答案。阈值取 12
    是为了只抓整句照抄；命中项会在 independent-review.md 逐条人工复核，不冒充
    自动判定。B 的负例/无答案样本 expected_evidence=[] 天然无泄漏面。
    """
    suspicious = []
    for r in _load():
        texts = []
        for cid in r.get("expected_evidence") or []:
            doc_id, unit = cid[len("REAL-"):].rsplit("-", 1)
            row = real_con.execute(
                "select c.body_text, c.heading, c.notes_text from contexts c"
                " where c.doc_id=? and c.unit_index=?", (doc_id, int(unit))).fetchone()
            if row:
                texts.append(" ".join(str(row[k] or "") for k in
                                      ("body_text", "heading", "notes_text")))
        ov = _lcs(r["query"], " ".join(texts))
        if ov >= 12:
            suspicious.append((r["id"], ov, r["query"][:60]))
    assert suspicious == [], (
        "疑似整句答案泄漏（LCS>=12）: %r；逐条人工复核见 independent-review.md"
        % suspicious)


# =========================================================================== #
# (3) 不过度依赖简单问句：口语化 / 无答案 / 课程专有覆盖比例
# =========================================================================== #
def test_question_style_coverage_is_not_trivial():
    samples = _load()
    assert len(samples) >= 20, "评测集规模过小（%d），不足以做 A/B 对比" % len(samples)
    rel = [r["relevance"] for r in samples]
    assert rel.count("positive") >= 10
    assert rel.count("negative") >= 1, "必须含负例（拒答能力）"
    assert rel.count("unanswerable") >= 1, "必须含无答案样本（拒答能力）"
    cats = {r["category"] for r in samples}
    assert "colloquial" in cats, "缺口语化提问"
    assert "course_specific" in cats, "缺课程专有问题"
    # 负例/无答案样本一律不得携带 expected_evidence（否则等于送答案）
    for r in samples:
        if r["relevance"] != "positive":
            assert r.get("expected_evidence") in (None, []), (
                "%s: %s 样本携带 expected_evidence（会削弱拒答审查）"
                % (r["id"], r["relevance"]))
