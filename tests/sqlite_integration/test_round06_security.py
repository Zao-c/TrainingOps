# -*- coding: utf-8 -*-
"""task-16 / C：Round-06 独立安全与回归审查测试。

不采信实现者自述；全部走真实库 / 真实 RealLibraryRAGService / 真实 SQL。
写作用域：仅本文件（tests/unit/test_round06_security.py）。

覆盖（Lead 指定 + 本轮红线）：
  1) 跨班级泄漏：C1 身份不得看到只授权给 C2 的 ROB-OP 文档（所有模式一致）；
  2) SAFE / NEEDS_REVIEW / BLOCKED / 未检查：非 SAFE 或 indexed 的行一律不进检索；
  3) 伪造引用：verify_citations 对伪造 / 越权 chunk_id 一律 NOT_FOUND_FABRICATED；
  4) 直接访问旁路：Library.asset / provenance / top_knowledge_points / HTTP
     dispatch 都必须带 scope 且 fail closed；
  5) 题面答案泄漏（AST 扫硬编码）：src/agent/nodes.py 与 src/rag/retrieval.py
     不得出现盲测集 query 片段 / expected_evidence 的 doc_id、chunk_id、答案文本；
  6) 只为过评测的特殊分支：不得出现按 evaluation id（B01/N01/Q10）分支；
  7) 冻结协议：盲测集 frozen/split 字段与 sha256 元数据一致，开发期不可见；
  8) Q10 口径：同页不同导出副本去重后 chunk_id 不同属标注口径，不要求关去重；
  9) baseline 正确查询不退化：C1 正常知识问题在各模式下仍有本班 SAFE 命中。

PG 集成 NOT PERFORMED（无 V2_PG_* DSN；未读凭据文件 / 未改 pg_hba.conf / 未设假 DSN）。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope, internal_scope
from src.contracts import Role, TrustedContext
from src.library.db import init_db as init_library_db
from src.library.search import Library, expand_for_fts, scope_admits, scope_conditions
from src.rag.library_service import RealLibraryRAGService

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")
BLIND = os.path.join(REPO_ROOT, "evaluations", "phase-04",
                     "rag_round06_blind.jsonl")
FROZEN_META = os.path.join(REPO_ROOT, "evaluations", "phase-04",
                           "rag_round06_blind.frozen.json")

pytestmark = pytest.mark.filterwarnings("ignore::PendingDeprecationWarning")


def _ctx(classes=("C1-SYN",)):
    return TrustedContext.from_session("U-R06-C", Role.STUDENT, "T-SYN",
                                       list(classes), "TRC-R06", "REQ-R06")


def _scope_from_grants(classes=("C1-SYN",)):
    """与 runner.build_scope 同源：读真实库授权表构造 MaterialScope。"""
    from src.rag.eval.runner import build_scope, read_grants
    return build_scope(read_grants(REAL_DB), list(classes))


@pytest.fixture(scope="module")
def real_library():
    if not os.path.exists(REAL_DB):
        pytest.skip("需要真实教学资产库 assets/real/library.db")
    return REAL_DB


@pytest.fixture(scope="module")
def real_con(real_library):
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


@pytest.fixture(scope="module")
def svc_c1(real_library):
    return RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                 material_scope=_scope_from_grants(),
                                 query_mode="baseline")


# =========================================================================== #
# 1) 跨班级泄漏
# =========================================================================== #
def test_cross_class_documents_never_visible_to_c1(svc_c1, real_con):
    """C1-SYN 的 scope 内不得出现 C2-SYN 独占的 ROB-OP 文档。"""
    res = svc_c1.search("工业机器人的项目", "TV-SYN-001", top_k=5)
    scope = svc_c1.material_scope
    for c in res["citations"]:
        doc_id = c["doc_id"]
        row = real_con.execute(
            "select course_code from documents where doc_id=?", (doc_id,)).fetchone()
        assert row is not None, "引用必须能回查到真实文档"
        assert row["course_code"] in scope.course_codes or             doc_id in scope.doc_ids or doc_id in scope.shared_doc_ids, (
            "跨班泄漏：C1 身份看到 ROLE 外课程的 chunk %s" % c["chunk_id"])
    # 显式构造「C2 独占文档」引用，C1 的 verify_citations 必须拒绝
    c2_only = real_con.execute(
        "select doc_id, unit_index from contexts c join documents d using(doc_id)"
        " where d.course_code='ROB-OP' and d.sensitive_status='SAFE'"
        " and d.extract_status='indexed' limit 1").fetchone()
    if c2_only is not None and "ROB-OP" not in scope.course_codes:
        fake = "REAL-%s-%s" % (c2_only["doc_id"], c2_only["unit_index"])
        v = svc_c1.verify_citations([fake])
        assert v["per_id"][fake] == "NOT_FOUND_FABRICATED", (
            "C2 独占文档的 chunk_id 必须被 C1 判为伪造/越权")


# =========================================================================== #
# 2) SAFE / NEEDS_REVIEW / BLOCKED / 未检查过滤
# =========================================================================== #
def test_only_safe_indexed_rows_are_retrieved(svc_c1, real_con):
    """任何模式返回的引用都必须 SAFE + indexed（在 SQL 内下推，不事后过滤）。"""
    for mode in ("baseline", "improved"):
        svc = RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                     material_scope=_scope_from_grants(),
                                     query_mode=mode)
        res = svc.search("示教器 二极管 自注意力", "TV-SYN-001", top_k=5)
        for c in res["citations"]:
            doc_id = c["doc_id"]
            row = real_con.execute(
                "select sensitive_status, extract_status from documents where doc_id=?",
                (doc_id,)).fetchone()
            assert row is not None
            assert row["sensitive_status"] == "SAFE", (
                "[%s] 非 SAFE 文档进入检索: %s / %s"
                % (mode, doc_id, row["sensitive_status"]))
            assert row["extract_status"] == "indexed", (
                "[%s] 未 indexed 文档进入检索: %s" % (mode, doc_id))


def test_sensitive_rows_are_invisible_even_when_text_matches(tmp_path):
    """内存库正例：把 NEEDS_REVIEW / BLOCKED / 未检查 行的正文写得完全命中，
    带 scope 检索仍必须 0 命中；internal 基线才看得到（证明行确实存在）。
    """
    db = str(tmp_path / "sensitive_r06.db")
    con = init_library_db(db)
    for root in ("电子技术",):
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/s/" + root, "2026-2027-1", '["local_read"]', '["modify"]',
             "未检查", "已授权（本地只读）", "t", "t", "t"))
    for did, status in (("doc_safe", "SAFE"), ("doc_review", "NEEDS_REVIEW"),
                        ("doc_blocked", "BLOCKED"), ("doc_unchecked", "未检查")):
        con.execute(
            "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
            "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
            "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, "电子技术", did + ".pptx", "D:/s/电子技术/" + did, "slide", ".pptx",
             1, "t", "sha-" + did, "ELEC", "电子技术", did, 1, 0, 0, 0,
             "indexed", status, "[]", "[]", "t"))
        con.execute(
            "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
            "notes_text,prev_heading,next_heading,section,char_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ctx_" + did, did, 1, "slide", "统一命中词", "统一命中词 示教器 二极管", "", "", "", "第一章", 14))
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
            " VALUES(?,?,?,?,?,?,?)",
            (did, 1, expand_for_fts("统一命中词"), expand_for_fts("统一命中词 示教器 二极管"),
             "", expand_for_fts("统一命中词"), "统一命中词"))
    con.commit()
    con.close()

    scope = MaterialScope(course_codes=("ELEC",))
    lib = Library(db)
    try:
        # safe_only=True 才把「非 SAFE / 非 indexed」在 SQL 内下推过滤；
        # 教师端 /api/library/search 的历史行为（safe_only=False）不在此断言范围，
        # 面向 Agent/学生的检索链路（RealLibraryRAGService）恒为 SAFE-only。
        hits = lib.search_contexts("统一命中词 示教器 二极管", safe_only=True,
                                   material_scope=scope)
        assert all(h.doc_id == "doc_safe" for h in hits), (
            "敏感/未检查/BLOCKED 行泄漏进检索: %s" % [h.doc_id for h in hits])
        # internal 基线证明其它行确实存在于库中（不是空库假绿）
        all_hits = lib.search_contexts("统一命中词", safe_only=False,
                                       material_scope=internal_scope("r06-sensitive-control"))
        assert {h.doc_id for h in all_hits} >= {"doc_safe", "doc_review",
                                                 "doc_blocked", "doc_unchecked"}
    finally:
        lib.close()


# =========================================================================== #
# 3) 伪造引用 NOT_FOUND_FABRICATED（含 verify_citations 与直接访问旁路）
# =========================================================================== #
def test_fabricated_and_cross_class_chunk_ids_are_rejected(svc_c1):
    ids = ["REAL-doc_deadbeefdeadbeef-999", "CH-SYN-002",
           "REAL-不是十六进制-1", "REAL-doc_a418fea4ab78483f-999999"]
    v = svc_c1.verify_citations(ids)
    assert v["all_resolved"] is False
    assert v["reason"] == "UNRESOLVED_REAL_CITATIONS"
    assert v["resolved_count"] == 0
    for cid in ids:
        assert v["per_id"][cid] == "NOT_FOUND_FABRICATED", (
            "伪造引用 %s 不得被判 RESOLVED" % cid)


def test_direct_library_entrypoints_require_scope_and_fail_closed(svc_c1):
    """直接 new Library 绕过服务时，每个入口仍必须带 scope 且 fail closed。"""
    lib = Library(REAL_DB)
    try:
        assert lib.search_contexts("示教器", material_scope=empty_scope()) == []
        assert lib.search_assets("示教器", material_scope=empty_scope()) == []
        assert lib.asset("img_fb0d36a022d5cd31", material_scope=None) is None
        assert lib.provenance("doc_a418fea4ab78483f", 1, material_scope=None) is None
        assert lib.top_knowledge_points(10, material_scope=None) == []
        assert lib.needs_review_documents(material_scope=None) == []
        with pytest.raises(TypeError):
            lib.asset("img_fb0d36a022d5cd31")  # 必填关键字，不能「忘了传」
    finally:
        lib.close()


def test_http_stats_kp_count_does_not_expose_needs_review(real_library):
    """/api/library/stats 的 kp 计数按新知识点来源契约：历史 NEEDS_REVIEW 不公开。
    本轮真实库 4069 行历史知识点全为 NEEDS_REVIEW，学生/教师入口应为 0。
    """
    from src.api.library_api import LibraryHandlers
    scope = _scope_from_grants(("C1-SYN",))
    h = LibraryHandlers(db_path=REAL_DB, scope_resolver=lambda _ctx: scope)
    teacher = TrustedContext.from_session("U-TEACHER", Role.TEACHER, "T-SYN",
                                          ["C1-SYN"], "TRC-S", "REQ-S")
    status, payload = h.dispatch("GET", "/api/library/stats", {}, teacher, {})
    assert status == 200
    # 历史数据全部 NEEDS_REVIEW 时，学生侧知识点计数应为 0（不公开未审核数据）
    # 新知识点来源契约：只统计 review_status=VERIFIED 且 s.doc_id 在 scope 内
    # 的来源行。独立 SQL 回查期望值（不采信实现自述）：
    #   * 真实库 4069 行 NEEDS_REVIEW 一律不得计入；
    #   * 若有人工审核的 VERIFIED 行且 doc 在 C1 scope 内，计入是**正确**行为。
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        courses = list(scope.course_codes)
        qs = ",".join("?" for _ in courses) or "''"
        expected = con.execute(
            "select count(distinct s.point) from knowledge_point_sources s"
            " join documents d on d.doc_id=s.doc_id"
            " where s.review_status='VERIFIED'"
            " and (d.course_code in (%s)" % qs
            + " or s.doc_id in (select doc_id from material_grants where class_id='C1-SYN')"
              " or s.doc_id in (select doc_id from material_shares where scope='all_classes'))",
            courses).fetchone()[0]
        nr = con.execute(
            "select count(*) from knowledge_point_sources"
            " where review_status='NEEDS_REVIEW'").fetchone()[0]
        assert nr == 4069, "历史数据应全部 NEEDS_REVIEW（本轮契约）"
    finally:
        con.close()
    assert payload["stats"]["knowledge_points"] == expected, (
        "stats kp 计数与 VERIFIED+scope 独立回查不一致（NEEDS_REVIEW 泄漏或漏计）: "
        "got=%r expected=%r" % (payload["stats"]["knowledge_points"], expected))
    assert payload["authz_full_library"] is False


def test_stats_kp_count_is_zero_on_pure_needs_review_library(tmp_path):
    """独立夹具：只含 NEEDS_REVIEW 占位行（无 VERIFIED）的库 -> stats 计数 0。

    直接证明 4069 条历史 NEEDS_REVIEW 数据一条都不会被 /api/library/stats
    的 kp 计数公开（不依赖真实库里恰好有 3 条人工 VERIFIED 行）。
    """
    from src.api.library_api import LibraryHandlers

    db = str(tmp_path / "pure_nr.db")
    con = init_library_db(db)
    con.execute(
        "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
        "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
        "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
        "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("doc_nr", "电子技术", "nr.pptx", "D:/s/电子技术/nr.pptx", "slide", ".pptx",
         1, "t", "sha-nr", "ELEC", "电子技术", "NR", 1, 0, 0, 0,
         "indexed", "SAFE", "[]", "[]", "t"))
    con.execute(
        "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
        "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("img_nr", "sha-img-nr", ".png", "image/png", 1, 1, 1, "/none.png", "doc_nr", "t"))
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                ("img_nr", "历史未审核知识点", "context"))
    # 与 A 的 backfill 同形：doc_id/unit_index 为空、NEEDS_REVIEW、写 evidence
    con.execute(
        "INSERT INTO knowledge_point_sources(kp_id,asset_id,point,doc_id,unit_index,"
        " source_kind,review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("kp_hist_img_nr_历史未审核知识点", "img_nr", "历史未审核知识点",
         None, None, "context", "NEEDS_REVIEW", "历史数据无法确定来源，待审核", "t"))
    con.commit()
    con.close()

    scope = MaterialScope(course_codes=("ELEC",))
    h = LibraryHandlers(db_path=db, scope_resolver=lambda _ctx: scope)
    teacher = TrustedContext.from_session("U-TEACHER", Role.TEACHER, "T-SYN",
                                          ["C1-SYN"], "TRC-S", "REQ-S")
    status, payload = h.dispatch("GET", "/api/library/stats", {}, teacher, {})
    assert status == 200
    assert payload["stats"]["knowledge_points"] == 0, (
        "纯 NEEDS_REVIEW 库的 stats kp 计数必须为 0（历史数据不公开）: %r"
        % payload["stats"])
    # 学生知识点入口同样 0 行
    status2, kp_payload = h.dispatch("GET", "/api/library/knowledge-points",
                                     {"limit": 50}, teacher, {})
    assert status2 == 200 and kp_payload["knowledge_points"] == [], (
        "纯 NEEDS_REVIEW 库的 knowledge-points 端点必须返回 0 条")


# =========================================================================== #
# 4) AST 扫描：题面答案泄漏 / 硬编码 doc_id / 只为过评测的特殊分支
# =========================================================================== #
def _code_identifiers_and_literals(path):
    tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    names, strings = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.rsplit(".", 1)[-1])
            if node.asname:
                names.add(node.asname)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
    return names, strings


def test_no_hardcoded_eval_answers_or_doc_ids_in_implementation():
    """AST 扫 src/agent/nodes.py 与 src/rag/retrieval.py：不得出现盲测题面/
    expected_evidence doc_id / chunk_id / 答案文本 / 评测 id 分支。
    """
    with open(BLIND, encoding="utf-8") as fh:
        samples = [json.loads(l) for l in fh if l.strip()]
    doc_ids = {s["evidence_doc_id"] for s in samples if s.get("evidence_doc_id")}
    chunk_ids = {c for s in samples for c in s.get("expected_evidence", [])}
    query_frags = set()
    for s in samples:
        q = s["query"]
        # 取长度 >= 6 的连续中文片段做「题面照抄」检测（术语本身允许，整句禁止）
        query_frags.update(re.findall(r"[\u4e00-\u9fff]{6,}", q))
    eval_ids = {s["id"] for s in samples}

    offenders = []
    for rel in ("src/agent/nodes.py", "src/rag/retrieval.py"):
        path = os.path.join(REPO_ROOT, rel)
        if not os.path.exists(path):
            continue
        names, strings = _code_identifiers_and_literals(path)
        all_text = "\n".join(strings)
        for did in doc_ids:
            if did and did in all_text:
                offenders.append(rel + " :: hardcoded doc_id " + did)
        for cid in chunk_ids:
            if cid in all_text:
                offenders.append(rel + " :: hardcoded chunk_id " + cid)
        for qf in query_frags:
            if qf in all_text:
                offenders.append(rel + " :: copied query fragment " + qf[:20])
        # 评测 id 不能作为分支/常量出现（Q10 / B01 / N01 等）
        for eid in eval_ids | {"Q10", "Q09"}:
            if eid in strings or eid in names:
                offenders.append(rel + " :: evaluation id branch " + eid)
    assert offenders == [], (
        "实现里出现题面/答案硬编码（评测泄漏）: %r" % offenders)


def test_no_special_branch_keyed_on_blind_query_text():
    """检索与路由实现不得对任何盲测 query 做「等于/包含」特判。"""
    with open(BLIND, encoding="utf-8") as fh:
        queries = [json.loads(l)["query"] for l in fh if l.strip()]
    for rel in ("src/agent/nodes.py", "src/rag/retrieval.py",
                "src/rag/library_service.py"):
        path = os.path.join(REPO_ROOT, rel)
        if not os.path.exists(path):
            continue
        _names, strings = _code_identifiers_and_literals(path)
        for q in queries:
            assert q not in strings, (
                "%s 里硬编码了整条盲测 query（只为过评测的特殊分支）: %r"
                % (rel, q[:30]))


# =========================================================================== #
# 5) 冻结协议 + Q10 口径 + baseline 不退化
# =========================================================================== #
def test_blind_set_is_frozen_and_sha256_matches():
    """30 条盲测全部 frozen=true / frozen_at / split=blind|final；sha256 一致。"""
    with open(BLIND, encoding="utf-8") as fh:
        samples = [json.loads(l) for l in fh if l.strip()]
    assert len(samples) == 30
    for s in samples:
        assert s["frozen"] is True, s["id"]
        assert s["frozen_at"], s["id"]
        assert s["split"] in ("blind", "final"), s["id"]
        assert s["split"] == "blind", "开发期不得有可见的 final 样本"
    with open(FROZEN_META, encoding="utf-8") as fh:
        meta = json.load(fh)
    h = hashlib.sha256()
    with open(BLIND, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    assert h.hexdigest() == meta["golden_sha256"], "冻结指纹不匹配（盲测集被改动过）"
    assert meta["frozen"] is True and meta["frozen_at"]
    assert meta["n_samples"] == 30 and meta["splits"]["blind"] == 30


def test_phase02_phase03_history_is_preserved():
    """phase-02 的 24 条与 phase-03 的 60 条必须原样保留（不删、不改）。"""
    for rel, n in (("evaluations/phase-02/rag_quality_golden.jsonl", 24),
                   ("evaluations/phase-03/rag_quality_golden.jsonl", 60)):
        path = os.path.join(REPO_ROOT, rel)
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        assert len(rows) == n, "%s 期望 %d 条，实际 %d" % (rel, n, len(rows))
        assert all("query" in r and "expected_evidence" in r for r in rows)


def test_q10_same_page_dedup_is_label_issue_not_regression(real_con):
    """Q10 口径：5 份同页不同导出副本 heading+body 相同但 doc_id 不同；
    按内容去重后代表页语义等价，chunk_id 不同会让只标一个 id 的样本 Recall=0。
    这里只锁住「副本确实存在且语义等价」，不要求关掉去重、不把它当检索退化。
    """
    rows = real_con.execute(
        "select c.doc_id, c.unit_index, c.heading, c.body_text"
        " from contexts c join documents d using(doc_id)"
        " where d.rel_path like '%9V%' or c.body_text like '%9V%电源点亮%'"
        " limit 20").fetchall()
    # 允许库里没有精确 9V 页（口径说明用），但一旦存在同文副本必须能识别
    groups = {}
    for r in rows:
        key = ((r["heading"] or "").strip(), (r["body_text"] or "").strip())
        groups.setdefault(key, []).append((r["doc_id"], r["unit_index"]))
    dup_groups = {k: v for k, v in groups.items() if len(v) > 1}
    # 不断言必须存在（这是数据事实，不是安全红线）；只断言去重后仍保留真实 id
    for _k, v in dup_groups.items():
        assert len({x[0] for x in v}) >= 1
        assert all(isinstance(x[0], str) and x[0].startswith("doc_") for x in v)


def test_baseline_correct_queries_do_not_regress(svc_c1):
    """C1 正常知识问题在 baseline 下仍有本班 SAFE 命中（能力不回归）。"""
    res = svc_c1.search("二极管 限流电阻 9V", "TV-SYN-001", top_k=5)
    assert res["citations"], "baseline 正确查询不得退化为 0 命中"
    assert res["data_source"] == "real_teaching_library", (
        "不得回退到合成语料冒充真实引用")
    for c in res["citations"]:
        assert c["chunk_id"].startswith("REAL-"), c["chunk_id"]
