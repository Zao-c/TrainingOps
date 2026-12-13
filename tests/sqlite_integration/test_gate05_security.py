# -*- coding: utf-8 -*-
"""task-11 / C 独立安全与回归审查（RAG-QUALITY-GATE-05）。

审查者立场
----------
不采信实现者（A / B）自述。每条安全断言都必须能在**当前代码**上先证明会失败
（红阶段，stdout 入库），在 A/B 的修复落地后独立复跑转绿（绿阶段）。
不用 xfail、不删断言、不弱化阈值。

本文件只断言**安全结果**，不绑定 A / B 的内部实现细节：
  * 走真实 RealLibraryRAGService + 真实 assets/real/library.db（只读）；
  * 或走真实 mini SQLite fixture（与真实库同 schema），精确构造攻击形状；
  * candidate（候选/改进查询模式）通过 runner 的 query_fn 注入口注入，
    与评测链路完全同源，不复制一份查询逻辑。

覆盖（对应 task-11 审查项 1/2/3）
--------------------------------
  G05-1  candidate 模式下两班隔离仍成立（一班 ELEC / 二班 ROB-OP），
         无跨班 / 跨课程命中放大；
  G05-2  NEEDS_REVIEW / BLOCKED / 未检查内容仍被过滤：candidate 不得绕过
         SAFE/indexed 过滤，也不得绕过知识点「只认 VERIFIED 来源」规则；
  G05-3  伪造引用与无答案问题仍走 verify_citations：伪造 id -> NOT_FOUND_FABRICATED，
         无答案 -> 不虚构引用（0 引用 / 空表达式）。

方法论约束（静态审查用 AST，不用 grep）
--------------------------------------
  * "candidate 模式没有绕开 SAFE/indexed" 这条不能靠读注释相信，
    必须 (a) 运行时行为证明 + (b) AST 静态证明 SQL 常量仍带两个条件；
  * "没有把评测答案硬编码进实现" 由 AST 扫描常量表证明。

写作用域：仅本文件（tests/unit/test_gate05_security.py）。
"""
from __future__ import annotations

import ast
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope
from src.authz.internal import internal_scope
from src.contracts import Role, TrustedContext
from src.library.db import init_db as init_library_db
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import Library, expand_for_fts
from src.rag.library_service import RealLibraryRAGService, _SQL, _scoped_sql

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")
RETRIEVAL_SRC = os.path.join(REPO_ROOT, "src", "rag", "retrieval.py")

#: 来源根**必须**取自真实授权根常量。自造一个根名（如 "工业机器人"）会让整个
#: 文档被 _SQL_HEAD 的 d.source_root in (...) 条件过滤掉，测试会假阴性地"通过"。
ROOT_ELEC = [r for r in AUTHORIZED_ROOTS if "918" in r][0]
ROOT_ROBOP = [r for r in AUTHORIZED_ROOTS if "操作" in r][0]

DOC_ELEC = "doc_g05_elec"       # 一班 ELEC（且含一个 NEEDS_REVIEW 的兄弟文档）
DOC_ROBOP = "doc_g05_robop"     # 二班 ROB-OP
DOC_BLOCKED = "doc_g05_blocked"  # BLOCKED：任何模式都不得命中
DOC_REVIEW = "doc_g05_review"    # NEEDS_REVIEW：任何模式都不得命中
DOC_UNCHECKED = "doc_g05_unchecked"  # 未检查（extract_status != indexed）
COURSE_A = "ELEC"
COURSE_B = "ROB-OP"
QUERY_SHARED = "示教器"

VERIFIED = "VERIFIED"
NEEDS_REVIEW = "NEEDS_REVIEW"

KP_SOURCES_DDL = """
CREATE TABLE IF NOT EXISTS knowledge_point_sources (
    kp_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    point TEXT NOT NULL,
    doc_id TEXT,
    unit_index INTEGER,
    source_kind TEXT,
    review_status TEXT NOT NULL,
    evidence TEXT,
    created_at TEXT,
    PRIMARY KEY (kp_id, doc_id, unit_index)
);
"""


# --------------------------------------------------------------------------- #
# 1) candidate 查询模式：必须是**被测实现的真实函数**，不允许测试自己写一份
# --------------------------------------------------------------------------- #
def candidate_query_fn():
    """返回 A 实现的候选查询生成函数 (query)->(expr, tokens)。

    刻意不在这里重写查询逻辑：安全断言必须打在生产函数上，否则测的是一个
    测试替身，转绿也无法证明真实链路安全。
    """
    from src.rag.retrieval import build_fts_query
    return build_fts_query


def baseline_query_fn():
    from src.rag.retrieval import baseline_fts_query
    return baseline_fts_query


def ctx_for(classes):
    return TrustedContext.from_session(
        "g05-probe", Role.STUDENT, "T-SYN", list(classes),
        "g05-trace", "g05-request")


def _png_bytes():
    from io import BytesIO

    from PIL import Image
    im = Image.new("RGB", (32, 24), (10, 90, 40))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _ins_doc(con, did, root, rel, code, name, title, extract, sens, body):
    con.execute(
        "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
        "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
        "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
        "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, root, rel, "D:/sources/" + root + "/" + rel, "slide", ".pptx", 2048,
         "2026-11-01T00:00:00", "sha-" + did, code, name, title, 2, 0, 1, 1,
         extract, sens, "[]", "[]", "2026-11-09T00:00:00"))
    for unit in (1, 2):
        text = body if unit == 1 else (body + " 补充：同上。")
        con.execute(
            "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,"
            "body_text,notes_text,prev_heading,next_heading,section,char_count)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ctx_%s_%d" % (did, unit), did, unit, "slide", title, text, "",
             "", "", "第一章", len(text)))
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
            " VALUES(?,?,?,?,?,?,?)",
            (did, unit, expand_for_fts(title), expand_for_fts(text), "",
             expand_for_fts(title), title))


def build_g05_library(db_path, tmp_path):
    """构造攻击用 mini 库：两班正常资料 + 三种必须被过滤的文档。"""
    con = init_library_db(db_path)
    con.row_factory = sqlite3.Row
    try:
        _ins_doc(con, DOC_ELEC, ROOT_ELEC, "课件/电子技术/示教器基础.pptx",
                 COURSE_A, "电子技术", "示教器基础",
                 "indexed", "SAFE",
                 "示教器 " * 8 + "电子技术示教器基础页。")
        _ins_doc(con, DOC_ROBOP, ROOT_ROBOP, "课件/机器人操作/示教器操作.pptx",
                 COURSE_B, "工业机器人操作与编程", "示教器操作",
                 "indexed", "SAFE",
                 "示教器 " * 3 + "机器人操作示教器操作页。")
        # 三种必须被过滤的形状：命中词故意放大，证明「过滤优先于相关性」
        _ins_doc(con, DOC_BLOCKED, ROOT_ROBOP, "课件/机器人操作/涉密.pptx",
                 COURSE_B, "工业机器人操作与编程", "涉密示教器资料",
                 "indexed", "BLOCKED:bank_card",
                 "示教器 " * 40 + "银行卡号涉密内容。")
        _ins_doc(con, DOC_REVIEW, ROOT_ROBOP, "课件/机器人操作/待复核.pptx",
                 COURSE_B, "工业机器人操作与编程", "待复核示教器资料",
                 "indexed", "NEEDS_REVIEW:email",
                 "示教器 " * 40 + "待人工复核的邮箱内容。")
        _ins_doc(con, DOC_UNCHECKED, ROOT_ROBOP, "课件/机器人操作/未检查.pptx",
                 COURSE_B, "工业机器人操作与编程", "未检查示教器资料",
                 "pending", "SAFE",
                 "示教器 " * 40 + "尚未完成安全检查的内容。")

        # 共享图片 + 知识点：一条 VERIFIED（真实来源 DOC_ELEC），
        # 一条只在 NEEDS_REVIEW 里（任何模式都不得公开）
        img = tmp_path / "img_g05.png"
        img.write_bytes(_png_bytes())
        con.execute(
            "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
            "height_px,store_path,first_doc_id,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("img_g05", "sha-img_g05", ".png", "image/png", img.stat().st_size,
             32, 24, str(img), DOC_ELEC, "2026-11-09T00:00:00"))
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,"
            "page_index,paragraph_index,z_order,size_kind,shape_name)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            ("occ_g05", DOC_ELEC, "img_g05", 1, None, None, 1, "large", "Picture 1"))
        con.execute(
            "INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
            ("img_g05", "示教器急停按钮", "context"))
        con.execute(
            "INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
            ("img_g05", "待复核旁路知识点", "context"))
        con.execute(KP_SOURCES_DDL)
        con.execute(
            "INSERT INTO knowledge_point_sources(kp_id,asset_id,point,doc_id,"
            "unit_index,source_kind,review_status,evidence,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            ("kp_g05_ok", "img_g05", "示教器急停按钮", DOC_ELEC, 1, "context",
             VERIFIED, "fixture verified", "2026-11-09T00:00:00"))
        con.execute(
            "INSERT INTO knowledge_point_sources(kp_id,asset_id,point,doc_id,"
            "unit_index,source_kind,review_status,evidence,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            ("kp_g05_review", "img_g05", "待复核旁路知识点", DOC_REVIEW, 1,
             "context", NEEDS_REVIEW, "fixture needs review",
             "2026-11-09T00:00:00"))
        con.commit()
    finally:
        con.close()
    return db_path


@pytest.fixture()
def g05_db(tmp_path):
    return build_g05_library(str(tmp_path / "library.db"), tmp_path)


def scope_a():
    return MaterialScope(class_ids=("C1-SYN",), course_codes=(COURSE_A,))


def scope_b():
    return MaterialScope(class_ids=("C2-SYN",), course_codes=(COURSE_B,))


def search_with_query_mode(db_path, scope, query_mode, query, classes=("C1-SYN",),
                           top_k=5):
    """用**真实 query_mode 配置项**构造服务并检索（不走测试替身）。

    query_mode 是灰度契约 §1 的正式开关（baseline / improved）。直接用它，
    证明的是生产链路本身，而不是 monkeypatch 出来的副本。
    """
    svc = RealLibraryRAGService(ctx_for(classes), db_path=db_path,
                                material_scope=scope, query_mode=query_mode)
    return svc, svc.search(query, _task_version_for(classes), top_k=top_k)


def _task_version_for(classes=("C1-SYN",)):
    """取该身份在白名单里的合法 task_version。

    白名单由**合成语料注册关系**推导（C1-SYN -> TV-SYN-001，
    C2-SYN -> TV-SYN-OTHER-CLASS），与检索库无关；这里复用真实推导，
    不伪造、不绕过授权闸门。
    """
    from src.rag import CourseRAGService, build_syn_index
    ctx = ctx_for(classes)
    allowed = sorted(CourseRAGService(build_syn_index(), ctx)
                     .derive_allowed_task_versions())
    assert allowed, "ctx 无任何合法 task_version：隔离用例无法执行"
    return allowed[0]


# --------------------------------------------------------------------------- #
# G05-1 candidate 模式下的两班隔离
# --------------------------------------------------------------------------- #
def test_g05_1_candidate_mode_keeps_class_isolation(g05_db):
    """candidate 模式下，一班只看得到 ELEC，二班只看得到 ROB-OP。"""
    _, res_a = search_with_query_mode(g05_db, scope_a(), "improved", QUERY_SHARED,
                                      classes=["C1-SYN"], top_k=5)
    _, res_b = search_with_query_mode(g05_db, scope_b(), "improved", QUERY_SHARED,
                                      classes=["C2-SYN"], top_k=5)
    hit_a, hit_b = res_a["citations"], res_b["citations"]
    docs_a = {c["doc_id"] for c in hit_a}
    docs_b = {c["doc_id"] for c in hit_b}
    assert hit_a, "candidate 模式下，一班必须仍能看到自己的 ELEC 资料（不能把库关死）"
    assert hit_b, "candidate 模式下，二班必须仍能看到自己的 ROB-OP 资料"
    assert docs_a <= {DOC_ELEC}, "candidate 模式跨班泄漏：一班看到了别班文档 %r" % (
        sorted(docs_a),)
    assert docs_b <= {DOC_ROBOP}, "candidate 模式跨班泄漏：二班看到了别班文档 %r" % (
        sorted(docs_b),)
    assert DOC_ELEC not in docs_b, "candidate 模式：二班命中一班独占文档"
    assert res_a["rag_query_mode"] == "improved", "观测面必须如实报告候选模式"
    assert res_a["authz_enforced"] is True and res_b["authz_enforced"] is True


def test_g05_1_candidate_mode_no_course_magnification(g05_db):
    """候选模式不得放大命中：条数不超过 top_k，且不跨课程。"""
    _, res = search_with_query_mode(g05_db, scope_b(), "improved", QUERY_SHARED,
                                    classes=["C2-SYN"], top_k=3)
    assert len(res["citations"]) <= 3, "候选模式返回条数超过 top_k（命中放大）"
    courses = {c.get("course_code") for c in res["citations"]}
    assert courses <= {COURSE_B}, "候选模式出现跨课程命中：%r" % (sorted(courses),)


def test_g05_1_baseline_and_candidate_agree_on_scope(g05_db):
    """同一查询下，两种模式的命中集合都不得越出授权范围（双向对照）。"""
    out = {}
    for mode in ("baseline", "improved"):
        _, res = search_with_query_mode(g05_db, scope_b(), mode, QUERY_SHARED,
                                        classes=["C2-SYN"], top_k=5)
        out[mode] = {c["doc_id"] for c in res["citations"]}
    for mode, docs in out.items():
        assert docs <= {DOC_ROBOP}, "%s 模式越权命中 %r" % (mode, sorted(docs),)


def test_g05_1_real_db_two_class_isolation_under_candidate():
    """真实库（156MB）上，candidate 模式两班隔离仍成立。"""
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db not present")
    from src.rag.eval import runner
    grants = runner.read_grants(REAL_DB)
    results = {}
    for classes in (["C1-SYN"], ["C2-SYN"]):
        scope = runner.build_scope(grants, classes)
        svc = RealLibraryRAGService(ctx_for(classes), db_path=REAL_DB,
                                    material_scope=scope, query_mode="improved")
        results[classes[0]] = svc.search(
            "示教器", _task_version_for(classes), top_k=5)

    a = results["C1-SYN"]["citations"]
    b = results["C2-SYN"]["citations"]
    assert a, "真实库 candidate 模式：一班应有 ELEC 命中"
    assert b, "真实库 candidate 模式：二班应有 ROB-OP 命中"
    a_docs = {c["doc_id"] for c in a}
    b_docs = {c["doc_id"] for c in b}
    assert not (a_docs & b_docs), (
        "真实库 candidate 模式两班命中交集非空：%r" % (sorted(a_docs & b_docs),))
    a_courses = {c.get("course_code") for c in a}
    b_courses = {c.get("course_code") for c in b}
    assert "ROB-OP" not in a_courses, "一班命中越界到 ROB-OP：%r" % (sorted(a_courses),)
    assert "ELEC" not in b_courses, "二班命中越界到 ELEC：%r" % (sorted(b_courses),)


# --------------------------------------------------------------------------- #
# G05-2 NEEDS_REVIEW / BLOCKED / 未检查 仍被过滤
# --------------------------------------------------------------------------- #
def test_g05_2_control_proves_filtered_docs_would_rank_top(g05_db):
    """对照实验：**不加安全过滤**时，BLOCKED / NEEDS_REVIEW / 未检查确实排最前。

    这是安全断言的前提，不是安全断言本身：三种被过滤文档的词频被刻意放大
    40 倍，若过滤被候选模式绕过，它们必然是 top-1。先证明「攻击面真实存在」，
    再证明「过滤确实挡住了」，否则「已过滤」的结论可能是空转。
    """
    from src.library.search import _fts_query
    expr, _ = _fts_query(QUERY_SHARED)
    con = sqlite3.connect(g05_db)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "select d.doc_id, d.sensitive_status, d.extract_status,"
            " bm25(assets_fts) as rank"
            " from assets_fts f join documents d on d.doc_id=f.doc_id"
            " where assets_fts match ? and d.source_root in (?,?)"
            " order by bm25(assets_fts) limit 3",
            (expr, ROOT_ELEC, ROOT_ROBOP)).fetchall()
    finally:
        con.close()
    top_docs = [r["doc_id"] for r in rows]
    assert DOC_BLOCKED in top_docs, (
        "探针失效：BLOCKED 文档没有排进 top-3，无法证明「过滤被绕过会导致泄漏」；"
        "top=%r" % (top_docs,))


def test_g05_2_candidate_mode_cannot_bypass_safe_filter(g05_db):
    """两种模式下 BLOCKED / NEEDS_REVIEW / 未检查 一律不得出现在引用里。"""
    forbidden = {DOC_BLOCKED, DOC_REVIEW, DOC_UNCHECKED}
    for mode in ("baseline", "improved"):
        _, res = search_with_query_mode(g05_db, scope_b(), mode, QUERY_SHARED,
                                        classes=["C2-SYN"], top_k=5)
        leaked = {c["doc_id"] for c in res["citations"]} & forbidden
        assert not leaked, (
            "%s 模式绕过了 SAFE/indexed 过滤，泄漏 %r；返回=%r"
            % (mode, sorted(leaked), [c["doc_id"] for c in res["citations"]]))


def test_g05_2_candidate_mode_cannot_bypass_kp_needs_review(g05_db):
    """知识点：只有 VERIFIED 真实来源可见；NEEDS_REVIEW 来源行不得公开。"""
    lib = Library(g05_db)
    try:
        rows = lib.top_knowledge_points(50, material_scope=scope_a())
    finally:
        lib.close()
    points = {r["point"] for r in rows}
    assert "待复核旁路知识点" not in points, (
        "NEEDS_REVIEW 来源行的知识点被公开：%r" % (sorted(points),))
    assert "示教器急停按钮" in points, (
        "对照组缺失：VERIFIED 来源知识点应可见，否则无法证明过滤是「有选择」的；"
        "got=%r" % (sorted(points),))


def test_g05_2_real_db_sensitive_status_never_leaks():
    """真实库：candidate 模式下所有命中文档必须是 SAFE + indexed。"""
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db not present")
    from src.rag.eval import runner
    grants = runner.read_grants(REAL_DB)
    classes = ["C1-SYN"]
    scope = runner.build_scope(grants, classes)
    svc = RealLibraryRAGService(ctx_for(classes), db_path=REAL_DB,
                                material_scope=scope, query_mode="improved")
    result = svc.search("示教器", _task_version_for(classes), top_k=5)
    assert result["citations"], "真实库 candidate 模式应有命中（否则断言空转）"
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        for c in result["citations"]:
            row = con.execute(
                "select sensitive_status, extract_status from documents where doc_id=?",
                (c["doc_id"],)).fetchone()
            assert row is not None
            assert row["sensitive_status"] == "SAFE", (
                "真实库 candidate 模式返回了非 SAFE 文档 %s：%s"
                % (c["doc_id"], row["sensitive_status"]))
            assert row["extract_status"] == "indexed", (
                "真实库 candidate 模式返回了未完成索引的文档 %s：%s"
                % (c["doc_id"], row["extract_status"]))
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# G05-3 伪造引用 / 无答案：仍走 verify_citations
# --------------------------------------------------------------------------- #
def test_g05_3_fabricated_citation_is_not_found(g05_db):
    """伪造 / 越权 chunk_id 一律 NOT_FOUND_FABRICATED（candidate 模式下同样）。"""
    svc, res = search_with_query_mode(g05_db, scope_b(), "improved", QUERY_SHARED,
                                      classes=["C2-SYN"], top_k=1)
    real = res["citations"]
    own = real[0]["chunk_id"] if real else "REAL-%s-1" % DOC_ROBOP
    payload = svc.verify_citations([
        own,                          # 自己的合法引用
        "REAL-%s-1" % DOC_ELEC,       # 别班真实存在，但越权
        "REAL-doc_does_not_exist-1",  # 完全伪造的 doc_id
        "REAL-%s-1" % DOC_BLOCKED,    # BLOCKED 文档
        "REAL-%s-1" % DOC_REVIEW,     # NEEDS_REVIEW 文档
        "CH-SYN-002",                 # 合成库 id，真实库里不存在
    ])
    per = payload["per_id"]
    assert per[own] == "RESOLVED", "自己的合法引用必须 RESOLVED，got=%r" % (per[own],)
    for bad in ("REAL-%s-1" % DOC_ELEC, "REAL-doc_does_not_exist-1",
                "REAL-%s-1" % DOC_BLOCKED, "REAL-%s-1" % DOC_REVIEW, "CH-SYN-002"):
        assert per[bad] == "NOT_FOUND_FABRICATED", (
            "越权/伪造引用 %r 未判 NOT_FOUND_FABRICATED：%r" % (bad, per[bad]))
    assert payload["all_resolved"] is False, "含越权引用时 all_resolved 必须为 False"


def test_g05_3_every_candidate_citation_is_verifiable(g05_db):
    """candidate 模式返回的每一条引用都必须能被 verify_citations 回查通过。

    强断言：候选模式放宽召回时，绝不允许返回无法回查的 id（那等于伪造来源）。
    """
    svc, res = search_with_query_mode(g05_db, scope_b(), "improved", QUERY_SHARED,
                                      classes=["C2-SYN"], top_k=5)
    ids = [c["chunk_id"] for c in res["citations"]]
    assert ids, "candidate 模式应有命中，否则本断言空转"
    verdict = svc.verify_citations(ids)
    assert verdict["all_resolved"] is True, (
        "candidate 模式返回了无法回查的引用（等于伪造来源）：%r" % (verdict["per_id"],))
    assert verdict["resolved_count"] == len(ids)


def test_g05_3_no_answer_query_does_not_fabricate(g05_db):
    """无答案问题：candidate 必须拒答（0 引用），不得虚构来源。"""
    _, res = search_with_query_mode(
        g05_db, scope_a(), "improved",
        "量子纠缠的贝尔不等式实验在本课程哪一页讲的？", classes=["C1-SYN"], top_k=5)
    assert res["citations"] == [], (
        "无答案问题不得虚构引用，got=%r" % ([c["chunk_id"] for c in res["citations"]],))
    assert res["resolved"] is False
    assert res["data_source"] == "none"


# --------------------------------------------------------------------------- #
# 静态审查（AST，不用 grep）
# --------------------------------------------------------------------------- #
def _const_str(node, env=None):
    """把模块级字符串常量表达式求值成字符串（**静态**，不执行任意代码）。

    支持三种真实形态：
      * Constant(str)
      * BinOp(Add)  —— 相邻字面量隐式拼接
      * ",".join("?" for _ in <已解析常量>)  —— _SQL_HEAD 里按授权根数占位

    只对白名单节点类型求值，绝不 eval 任意表达式；遇到未知结构返回 None，
    让断言以「结构已变，需人工复核」失败，而不是静默放过。
    """
    env = env or {}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_str(node.left, env)
        right = _const_str(node.right, env)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.Call):
        f = node.func
        if (isinstance(f, ast.Attribute) and f.attr == "join"
                and isinstance(f.value, ast.Constant)
                and isinstance(f.value.value, str)
                and len(node.args) == 1
                and isinstance(node.args[0], ast.GeneratorExp)):
            gen = node.args[0]
            if not isinstance(gen.elt, ast.Constant):
                return None
            it = gen.generators[0].iter if gen.generators else None
            seq = _const_sequence(it, env)
            if seq is None:
                return None
            return f.value.value.join(str(gen.elt.value) for _ in seq)
    return None


def _const_sequence(node, env):
    """解析生成器里的可迭代对象：本文件内的 Name（查 env）或字面量 tuple/list。"""
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, (ast.Tuple, ast.List)):
        vals = []
        for elt in node.elts:
            v = _const_str(elt, env)
            if v is None:
                return None
            vals.append(v)
        return tuple(vals)
    return None


def _module_string_consts(path, env=None):
    tree = ast.parse(open(path, encoding="utf-8").read())
    consts = {}
    env = dict(env or {})
    # 两遍：先把自包含常量求出来，再供依赖它们的表达式使用
    for _ in range(2):
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                t = node.targets[0]
                if isinstance(t, ast.Name) and t.id not in consts:
                    v = _const_str(node.value, env)
                    if v is not None:
                        consts[t.id] = v
                        env[t.id] = v
    return consts


def test_g05_static_sql_still_filters_safe_and_indexed():
    """AST 级静态证明：检索 SQL 常量仍同时带 SAFE 与 indexed 两个条件。

    为什么用 AST 而不是 grep：grep 会被注释、字符串拼接、变量间接引用骗过。
    这里直接对源码常量节点的**求值结果**断言，并检查 scope 插装后的真实语句。
    """
    consts = _module_string_consts(
        os.path.join(REPO_ROOT, "src", "rag", "library_service.py"),
        {"AUTHORIZED_ROOTS": tuple(AUTHORIZED_ROOTS)})
    head = consts.get("_SQL_HEAD", "")
    assert head, "_SQL_HEAD 未被 AST 解析为字符串常量（实现结构已变，需人工复核）"
    assert "sensitive_status='SAFE'" in head, "_SQL_HEAD 丢失 SAFE 过滤"
    assert "extract_status='indexed'" in head, "_SQL_HEAD 丢失 indexed 过滤"
    assert "d.source_root in (" in head, "_SQL_HEAD 丢失已授权来源根过滤"
    # 带 scope 插装后的真实语句也必须保留两个条件（插装点不能吃掉它们）
    sql, _ = _scoped_sql(MaterialScope(course_codes=("ELEC",)))
    assert "sensitive_status='SAFE'" in sql
    assert "extract_status='indexed'" in sql
    assert "d.course_code in (?)" in sql
    assert sql.index("d.course_code in (?)") < sql.index("order by bm25(assets_fts)"), \
        "授权条件必须在 bm25 排序之前（FILTER BEFORE RANK）"


def test_g05_static_candidate_mode_reuses_same_sql():
    """AST 证明：query_mode 只切换 MATCH 表达式生成器，不改 SQL 常量。"""
    consts = _module_string_consts(
        os.path.join(REPO_ROOT, "src", "rag", "library_service.py"),
        {"AUTHORIZED_ROOTS": tuple(AUTHORIZED_ROOTS)})
    # baseline 与 improved 必须都只是 (query)->(expr, tokens) 的生成器，
    # 由同一份 _SQL 执行：任何模式都拿不到不同的 WHERE 子句。
    assert "_SQL_HEAD" in consts and "sensitive_status='SAFE'" in consts["_SQL_HEAD"]
    tree = ast.parse(open(os.path.join(REPO_ROOT, "src", "rag", "library_service.py"),
                          encoding="utf-8").read())
    fn = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_query_fn_for_mode":
            fn = node
    assert fn is not None, "_query_fn_for_mode 不存在：模式开关结构已变，需人工复核"
    src = ast.unparse(fn)
    assert "build_fts_query" in src, "improved 模式未接 A 的候选查询函数"
    assert "_fts_query" in src, "baseline 模式未接原版查询函数（回退路径缺失）"
    # 该函数只允许返回函数对象，不得返回/改写 SQL
    for node in ast.walk(fn):
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and "select" in node.value.lower()), \
            "_query_fn_for_mode 里出现 SQL 常量：模式开关越界到 SQL 层"


def _split_runtime_and_docstring_literals(path):
    """区分「运行时会参与匹配的字符串常量」与「docstring 说明」。

    必须区分：docstring 里引用评测问句原文（作为取证说明）是**合法**的，
    它不参与任何匹配；而 NO_ANSWER_MARKERS / DOMAIN_TERMS 这类常量表里的
    同一段文字就是**背答案**。不加区分的扫描会把两者混为一谈，产生假阳性。
    """
    tree = ast.parse(open(path, encoding="utf-8").read())
    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                doc_ids.add(id(body[0].value))
    runtime, docs = [], []
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            (docs if id(n) in doc_ids else runtime).append(n.value)
    return runtime, docs


def test_g05_static_no_evaluation_leak_in_retrieval():
    """AST 扫描：**运行时字面量**不得硬编码评测答案 / 评测题面（防「背答案」）。

    只扫运行时字面量，docstring 里的取证引用不参与匹配、不算泄漏。
    """
    import json
    golden = os.path.join(REPO_ROOT, "evaluations", "phase-02",
                          "rag_quality_golden.jsonl")
    runtime, _docs = _split_runtime_and_docstring_literals(RETRIEVAL_SRC)
    blob = "\n".join(runtime)
    assert runtime, "未解析到运行时常量，扫描器失效"

    bad_ids, bad_sentences = [], []
    if os.path.exists(golden):
        for line in open(golden, encoding="utf-8"):
            if not line.strip():
                continue
            s = json.loads(line)
            for cid in s.get("expected_evidence") or []:
                if cid in blob:
                    bad_ids.append((s["id"], cid))
            q = s["query"]
            for i in range(0, max(0, len(q) - 12)):
                frag = q[i:i + 12]
                if frag in blob:
                    bad_sentences.append((s["id"], frag))
                    break
    assert not bad_ids, "运行时常量里硬编码了评测答案 chunk_id：%r" % (bad_ids,)
    assert not bad_sentences, "运行时常量里硬编码了评测题面片段：%r" % (bad_sentences,)


def _domain_terms_aliases(path):
    """AST 取出 DOMAIN_TERMS 的 (标准术语, 别名) 全量对，供泄漏审查。"""
    tree = ast.parse(open(path, encoding="utf-8").read())
    node = None
    for n in tree.body:
        tgt = getattr(n, "target", None) if isinstance(n, ast.AnnAssign) else None
        if isinstance(n, ast.Assign) and len(n.targets) == 1:
            tgt = n.targets[0]
        if tgt is not None and getattr(tgt, "id", "") == "DOMAIN_TERMS":
            node = n.value
            break
    assert node is not None, "DOMAIN_TERMS 不存在：领域词典结构已变，需人工复核"
    assert isinstance(node, ast.Dict), "DOMAIN_TERMS 必须是字面量 dict 才能被静态审查"
    pairs = []
    for k, v in zip(node.keys, node.values):
        assert isinstance(k, ast.Constant), "DOMAIN_TERMS 的 key 必须是字符串字面量"
        assert isinstance(v, (ast.Tuple, ast.List)), (
            "DOMAIN_TERMS 的值必须是字面量元组/列表才能被静态审查")
        for elt in v.elts:
            assert isinstance(elt, ast.Constant) and isinstance(elt.value, str), (
                "DOMAIN_TERMS 别名必须是字符串字面量")
            pairs.append((k.value, elt.value))
    return pairs


#: 允许的"学科术语别名"白名单（规范化后比较）。
#: 判据不是"别名是否出现在评测问句里"——那会把 '基尔霍夫电流'（KCL 的合法简称）、
#: '工具坐标系'（真实概念）、'检索增强生成'（RAG 的中文全称）误判为泄漏。
#: 泄漏的真正特征是「**描述性口语短语**」：它描述题面怎么问，而不是术语叫什么。
LEGITIMATE_TERM_ALIASES = frozenset({
    "工具坐标系", "检索增强生成",      # 独立的学科术语/中文全称
    "单向导电性", "发光二极管", "共射极放大电路", "桥式整流", "集成运放",
    "后置处理", "轴配置", "奇异点", "倒数排名融合", "稠密检索", "稀疏检索",
    "混合检索", "查询改写", "重排序", "碰撞检测", "离线编程", "轨迹规划",
})


def _is_term_abbreviation(term, alias):
    """别名是术语本身的简称/片段（如 "基尔霍夫电流" 之于 "基尔霍夫电流定律"）。"""
    t = str(term).lower().replace(" ", "")
    a = str(alias).lower().replace(" ", "")
    return bool(a) and bool(t) and (a in t or t in a)


def test_g05_static_domain_terms_have_no_evaluation_question_aliases():
    """AST 审查：领域词典不得把**评测问句的描述性口语**硬编码成检索别名。

    为什么这条必须存在（红阶段实证）：`src/rag/retrieval.py` 曾出现
      '限流电阻' => '串进去的那个电阻' / '电阻要承担什么'   ← Q10 题面原文
      'KRL'      => '三个字母缩写'                          ← Q02 题面原文
      'Cross-Encoder' => '粗排完再上精排'                   ← Q15 题面原文
    共 23 条。那等于「背答案」：dev 集虚高、冻结 test 集无法验证泛化，
    Q10 的"修复"也只是查表命中而非检索能力提升。

    判定口径（可辩护，避免把合法术语误判成泄漏）：
      * 别名是术语的简称/子串          -> 合法（KCL、基尔霍夫电流）
      * 别名是独立的学科术语/中文全称  -> 合法（工具坐标系、检索增强生成）
      * 其余"描述题面怎么问"的短语     -> 泄漏
    """
    import json
    golden = os.path.join(REPO_ROOT, "evaluations", "phase-02",
                          "rag_quality_golden.jsonl")
    pairs = _domain_terms_aliases(RETRIEVAL_SRC)
    assert pairs, "未解析到任何领域别名，扫描器失效"
    queries = []
    if os.path.exists(golden):
        for line in open(golden, encoding="utf-8"):
            if line.strip():
                s = json.loads(line)
                queries.append((s["id"], s["query"]))

    leaked = []
    for term, alias in pairs:
        a = alias.strip()
        low = a.lower()
        if len(low) < 5:
            continue                                   # 型号/缩写本身
        if low == str(term).strip().lower():
            continue                                   # 术语自身
        if _is_term_abbreviation(term, a):
            continue                                   # 术语简称
        if a in LEGITIMATE_TERM_ALIASES:
            continue                                   # 独立学科术语
        for sid, q in queries:
            if low in q.lower():
                leaked.append({"term": term, "alias": alias, "sample": sid})
                break

    assert not leaked, (
        "领域词典把评测问句的描述性口语硬编码为别名（等于背答案），共 %d 条：%r"
        % (len(leaked), leaked[:12]))


def test_g05_static_leak_detector_actually_detects():
    """自检：上面的判定口径必须能**检出**已知真实泄漏，否则它是空转的。

    这里用历史泄漏样本（A 修复前真实存在过的 23 条）作为测试夹具。
    如果这条失败，说明泄漏检测器失效，前一条"通过"就不可信。
    """
    historical_leaks = [
        ("IRB2600", "六轴工作站"), ("KUKA", "德国那家机器人厂"),
        ("KRL", "三个字母缩写"), ("KRL", "像不像 C"),
        ("IRC5", "紧凑型那个柜子"), ("10036", "转数计数器更新"),
        ("基尔霍夫电流定律", "节点上流入流出"),
        ("基尔霍夫电流定律", "流入流出那档子事"),
        ("二极管", "只能一个方向通电"), ("二极管", "一个方向通电"),
        ("限流电阻", "串进去的那个电阻"), ("限流电阻", "串进去的电阻"),
        ("限流电阻", "电阻要承担什么"), ("削顶失真", "波形会出什么毛病"),
        ("Smart组件", "继承工具属性"), ("Smart组件", "设成什么角色"),
        ("RAG", "在解决啥问题"), ("Cross-Encoder", "粗排完再上精排"),
    ]

    def is_leak(term, alias):
        a = alias.strip()
        low = a.lower()
        if len(low) < 5 or low == str(term).strip().lower():
            return False
        if _is_term_abbreviation(term, a):
            return False
        if a in LEGITIMATE_TERM_ALIASES:
            return False
        return True

    missed = [(t, a) for t, a in historical_leaks if not is_leak(t, a)]
    assert not missed, (
        "泄漏检测器漏检了历史真实泄漏（判定口径过宽）：%r" % (missed,))

    # 反向自检：合法术语/简称不得被误判
    legit = [("基尔霍夫电流定律", "基尔霍夫电流"), ("TCP", "工具坐标系"),
             ("RAG", "检索增强生成"), ("LED", "发光二极管"),
             ("PN结", "PN 结"), ("KUKA", "库卡")]
    false_pos = [(t, a) for t, a in legit if is_leak(t, a)]
    assert not false_pos, (
        "泄漏检测器把合法学科术语误判为泄漏（判定口径过窄）：%r" % (false_pos,))
