# -*- coding: utf-8 -*-
"""task-4 / C 独立反向攻击测试 (2/2): 知识点真实来源 + 共享图片跨课程复用。

攻击面（A 的修复必须挡住的全部形状）
------------------------------------------------------------------------
* knowledge_points 只有 (asset_id, point, source)：一张图出现在两班文档里时，
  旧 occurrences 宽松绕法会把「别班文档讲过的知识点」算作本班可见（S11 已证明
  聚合越权，但共享图片 + 真实来源只属别班这一形状是独立漏洞）。
* 修复口径：knowledge_point_sources 里 review_status='VERIFIED' 且 s.doc_id 在
  scope 内的来源行才可见；NEEDS_REVIEW / 表缺失 / backfill 前 / 空来源行 /
  孤儿行一律 fail closed（0 命中，不抛异常，不回退到 occurrences）。
* 本文件**只断言安全结果**：本班学生/教师看不到别班知识点名称与计数，
  不绑定 A 的表名/常量名之外的内部实现细节；表结构按 A 同步的口径构造，
  但查询一律走真实 Library / LibraryHandlers 公共入口 + 真实 SQLite。

红阶段（A 修复前）：top_knowledge_points / asset() / LibraryHandlers._stats()
走 occurrences EXISTS，共享图片让别班知识点泄漏 -> 本文件断言必然失败。
绿阶段（A 修复后）：按 VERIFIED 来源行过滤 -> 转绿。

写作用域：仅本文件（tests/unit/test_kp_source_crossclass_attack.py）。
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope
from src.authz.internal import internal_scope
from src.contracts import TrustedContext
from src.library.db import init_db as init_library_db
from src.library.search import Library, expand_for_fts

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 两个班、两份文档、一张**共享图片**（同时出现在两班文档里）
ROOT_A = "918制教学计划表及教案"
ROOT_B = "工业机器人"
DOC_A = "doc_class_a"          # 一班 ELEC
DOC_B = "doc_class_b"          # 二班 ROB-OP（知识点的唯一真实来源）
SHARED_ASSET = "img_shared"    # 同一张图出现在 DOC_A 与 DOC_B
COURSE_A = "ELEC"
COURSE_B = "ROB-OP"
# 关键：这个知识点**只在二班文档里真正讲过**（真实来源 = DOC_B / unit 1）
KP_ONLY_B = "二班专属气路装配知识点"
KP_A = "一班示教器急停"
VERIFIED = "VERIFIED"
NEEDS_REVIEW = "NEEDS_REVIEW"

# A 同步的 knowledge_point_sources 列（主键含 doc_id+unit_index）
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


def _insert_doc(con, did, root, course, title, body, aid):
    con.execute(
        "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
        "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
        "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
        "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, root, "课件/" + did + ".pptx", "D:/sources/" + root + "/" + did,
         "slide", ".pptx", 1024, "t", "sha-" + did, course, title, title,
         1, 0, 1, 1, "indexed", "SAFE", "[]", "[]", "t"))
    con.execute(
        "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
        "notes_text,prev_heading,next_heading,section,char_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("ctx_" + did, did, 1, "slide", title, body, "", "", "", "第一章", len(body)))
    con.execute(
        "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
        " VALUES(?,?,?,?,?,?,?)",
        (did, 1, expand_for_fts(title), expand_for_fts(body), "", expand_for_fts(title), title))
    # 共享图片在两份文档里各出现一次
    con.execute(
        "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
        "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
        ("occ_" + did + "_" + aid, did, aid, 1, None, None, 1, "large", "P"))


def _build_shared_asset_db(db_path, *, with_sources_table=True, backfill=False,
                           review_status=VERIFIED, source_doc_id=DOC_B):
    """构造共享图片跨课程库。

    with_sources_table=False  -> 表缺失（backfill 前 / 旧库）
    backfill=True             -> 来源行是 NEEDS_REVIEW（历史数据无法确定来源）
    review_status=NEEDS_REVIEW -> 同上，单条 NEEDS_REVIEW 行
    source_doc_id=DOC_B       -> 知识点真实来源只属二班（一班不应可见）
    """
    con = init_library_db(db_path)
    for root in (ROOT_A, ROOT_B):
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/sources/" + root, "2026-2027-1", '["local_read"]', '["modify"]',
             "未检查", "已授权（本地只读）", "t", "test", "attack fixture"))

    con.execute(
        "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
        "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (SHARED_ASSET, "sha-shared", ".png", "image/png", 1, 1, 1, "/none.png",
         DOC_A, "t"))

    _insert_doc(con, DOC_A, ROOT_A, COURSE_A, "一班示教器", "示教器急停与安全确认",
                SHARED_ASSET)
    _insert_doc(con, DOC_B, ROOT_B, COURSE_B, "二班夹爪", "夹爪气路装配与检查",
                SHARED_ASSET)

    # knowledge_points 是 asset 级标签：旧 schema 下本班只要看得见这张共享图，
    # 就能连带看到挂在它上面的全部知识点（含只属二班的 KP_ONLY_B）。
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                (SHARED_ASSET, KP_A, "context"))
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                (SHARED_ASSET, KP_ONLY_B, "context"))

    if with_sources_table:
        con.executescript(KP_SOURCES_DDL)
        # 一班自己的知识点：VERIFIED 且来源 doc 在一班
        con.execute(
            "INSERT INTO knowledge_point_sources(kp_id,asset_id,point,doc_id,unit_index,"
            " source_kind,review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("kp_a_1", SHARED_ASSET, KP_A, DOC_A, 1, "ingest", VERIFIED,
             "当前解析文档 DOC_A 第1页", "t"))
        # 二班专属知识点：真实来源只属二班（VERIFED 时一班仍不得见）
        rs = NEEDS_REVIEW if (backfill or review_status == NEEDS_REVIEW) else VERIFIED
        evidence = ("历史数据无法确定来源，待审核"
                    if rs == NEEDS_REVIEW else "当前解析文档 DOC_B 第1页")
        con.execute(
            "INSERT INTO knowledge_point_sources(kp_id,asset_id,point,doc_id,unit_index,"
            " source_kind,review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("kp_b_1", SHARED_ASSET, KP_ONLY_B,
             None if rs == NEEDS_REVIEW else source_doc_id,
             None if rs == NEEDS_REVIEW else 1,
             "backfill" if rs == NEEDS_REVIEW else "ingest", rs, evidence, "t"))
    con.commit()
    con.close()


@pytest.fixture()
def shared_db(tmp_path):
    db = str(tmp_path / "shared.db")
    _build_shared_asset_db(db)
    return db


@pytest.fixture()
def lib(shared_db):
    library = Library(shared_db)
    try:
        yield library
    finally:
        library.close()


def _scope_a():
    return MaterialScope(course_codes=(COURSE_A,))


def _scope_b():
    return MaterialScope(course_codes=(COURSE_B,))


def _teacher_ctx():
    return TrustedContext.from_session("U-TEACHER", "teacher", "T-SYN",
                                       ["C1-SYN"], "TRC-KP", "REQ-KP")


# =========================================================================== #
# ② 共享图片跨课程复用：知识点真实来源只属别班 -> 本班不可见
# =========================================================================== #
def test_shared_asset_kp_real_source_only_other_class_is_invisible(lib):
    """核心攻击：同一 asset 出现在两班文档，KP_ONLY_B 真实来源只属二班。

    一班 scope=ELEC 不得看到 KP_ONLY_B 的名称或词频；但必须仍能看到 KP_A
    （能力不回归）。用显式合法内部凭据做全库正对照，证明数据确实存在。
    """
    baseline = internal_scope("C attack: verify data exists (full-library control)")
    every = {r["point"]: r["n"] for r in lib.top_knowledge_points(
        50, material_scope=baseline)}
    assert KP_ONLY_B in every, "前置条件：二班知识点确实存在于库中（不是空库假绿）"
    assert KP_A in every

    a_kp = {r["point"] for r in lib.top_knowledge_points(50, material_scope=_scope_a())}
    assert KP_ONLY_B not in a_kp, (
        "跨课程泄漏：共享图片让一班看到只属二班 ROB-OP 文档的知识点 %r" % KP_ONLY_B)
    assert KP_A in a_kp, "能力不回归：一班自己的 VERIFIED 知识点仍须可见"

    b_kp = {r["point"] for r in lib.top_knowledge_points(50, material_scope=_scope_b())}
    assert KP_ONLY_B in b_kp, "能力不回归：二班必须能看到自己文档讲过的知识点"


def test_shared_asset_detail_does_not_leak_other_class_kp(lib):
    """asset() 详情回显的 knowledge_points 同样按真实来源过滤，不得整包回显。"""
    d = lib.asset(SHARED_ASSET, material_scope=_scope_a())
    assert d is not None, "一班看得见这张共享图本身（它在自己文档里出现过）"
    assert KP_ONLY_B not in d["knowledge_points"], (
        "asset 详情把只属二班的知识点整包回显给一班（元数据旁路）")
    assert KP_A in d["knowledge_points"]


# =========================================================================== #
# ③ 跨班知识点 / 历史 NEEDS_REVIEW 数据不得默认向学生公开（全形状 fail closed）
# =========================================================================== #
@pytest.mark.parametrize("kw,label", [
    ({"with_sources_table": False}, "table_missing_before_backfill"),
    ({"with_sources_table": True, "backfill": True}, "after_backfill_NEEDS_REVIEW"),
    ({"with_sources_table": True, "review_status": NEEDS_REVIEW}, "single_NEEDS_REVIEW_row"),
])
def test_kp_source_fail_closed_when_unverifiable(tmp_path, kw, label):
    """表缺失 / backfill 前 / 空来源行 / NEEDS_REVIEW：一律 0 命中、不抛异常。

    绝不回退到旧 occurrences 宽松绕法（那会把别班知识点算给本班）。
    """
    db = str(tmp_path / (label + ".db"))
    _build_shared_asset_db(db, **kw)
    lib = Library(db)
    try:
        # 合法 scope（一班）下：任何不可核验的知识点都不得出现
        rows = lib.top_knowledge_points(50, material_scope=_scope_a())
        assert all(r["point"] != KP_ONLY_B for r in rows), (
            "[%s] 不可核验/NEEDS_REVIEW 的二班知识点被公开" % label)
        # 且不得异常穿透（必须确定性 0 命中，不是 500）
        # 表缺失时更不能抛「no such table」把请求打挂
    finally:
        lib.close()


def test_empty_source_rows_fail_closed(tmp_path):
    """空来源行（无 VERIFIED 来源指向本班 doc）一律 0 命中。"""
    db = str(tmp_path / "empty_sources.db")
    _build_shared_asset_db(db)
    con = sqlite3.connect(db)
    con.execute("DELETE FROM knowledge_point_sources")
    con.commit()
    con.close()
    lib = Library(db)
    try:
        assert lib.top_knowledge_points(50, material_scope=_scope_a()) == [], (
            "来源表为空时不得回退到 occurrences 宽松绕法")
        assert lib.top_knowledge_points(50, material_scope=_scope_b()) == []
    finally:
        lib.close()


def test_orphan_source_rows_fail_closed(tmp_path):
    """孤儿来源行（doc_id 指向不存在的文档）不得被当成授权来源。"""
    db = str(tmp_path / "orphan.db")
    _build_shared_asset_db(db)
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO knowledge_point_sources(kp_id,asset_id,point,doc_id,unit_index,"
        " source_kind,review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("kp_orphan", SHARED_ASSET, "孤儿知识点", "doc_never_existed", 9,
         "ingest", VERIFIED, "指向不存在的文档", "t"))
    con.commit()
    con.close()
    lib = Library(db)
    try:
        points = {r["point"] for r in lib.top_knowledge_points(
            50, material_scope=_scope_a())}
        assert "孤儿知识点" not in points, (
            "孤儿 VERIFIED 行追溯不到真实文档，必须 fail closed")
    finally:
        lib.close()


def test_none_and_empty_scope_never_expose_kp(lib):
    """None / empty scope 依然 0 行（HARDEN-03 既有契约不回归）。"""
    assert lib.top_knowledge_points(50, material_scope=None) == []
    assert lib.top_knowledge_points(50, material_scope=empty_scope()) == []


# =========================================================================== #
# Lead 追加：/api/library/stats 的 knowledge_points 计数（第二个授权渲染点
# _scope_sql）也不得公开跨班 / NEEDS_REVIEW 数据
# =========================================================================== #
def test_http_stats_kp_count_excludes_other_class(shared_db):
    """teacher 调 /api/library/stats：kp 计数只含本班 VERIFIED 来源，不含别班。

    A 已获单点扩权把 _stats() 的 kp 计数改为 VERIFIED 来源行口径；此处独立复核：
    一班 teacher 的 stats.knowledge_points 不得把只属二班的 KP_ONLY_B 算进去。
    """
    from src.api.library_api import LibraryHandlers

    h = LibraryHandlers(db_path=shared_db, scope_resolver=lambda _ctx: _scope_a())
    status, payload = h.dispatch("GET", "/api/library/stats", {}, _teacher_ctx(), {})
    assert status == 200, payload
    assert payload["authz_full_library"] is False
    # 一班合法知识点只有 KP_A 一条 -> 计数不得超过 1；含 KP_ONLY_B 会变成 2
    assert payload["stats"]["knowledge_points"] <= 1, (
        "stats kp 计数把别班知识点算给一班（第二个授权渲染点泄漏）: %r"
        % payload["stats"])
    assert payload["stats"]["documents"] == 1, "一班只能统计到自己那份文档"


def test_http_stats_kp_count_ignores_needs_review(tmp_path):
    """backfill 后（NEEDS_REVIEW）stats kp 计数不得把历史数据公开给教师。"""
    from src.api.library_api import LibraryHandlers

    db = str(tmp_path / "stats_backfill.db")
    _build_shared_asset_db(db, with_sources_table=True, backfill=True)
    h = LibraryHandlers(db_path=db, scope_resolver=lambda _ctx: _scope_a())
    status, payload = h.dispatch("GET", "/api/library/stats", {}, _teacher_ctx(), {})
    assert status == 200
    # 只有 KP_A 一条 VERIFIED 且在本班；KP_ONLY_B 是 NEEDS_REVIEW -> 不得计入
    assert payload["stats"]["knowledge_points"] <= 1, (
        "NEEDS_REVIEW 历史数据被 stats kp 计数公开: %r" % payload["stats"])


def test_http_knowledge_points_endpoint_excludes_other_class(shared_db):
    """/api/library/knowledge-points 端点同样不得泄漏别班知识点名称/词频。"""
    from src.api.library_api import LibraryHandlers

    h = LibraryHandlers(db_path=shared_db, scope_resolver=lambda _ctx: _scope_a())
    status, payload = h.dispatch("GET", "/api/library/knowledge-points",
                                 {"limit": 50}, _teacher_ctx(), {})
    assert status == 200
    names = {r["point"] for r in payload["knowledge_points"]}
    assert KP_ONLY_B not in names, (
        "knowledge-points 端点回显了只属二班的知识点（跨班泄漏）")
    assert KP_A in names, "能力不回归：本班 VERIFIED 知识点仍须可见"


# =========================================================================== #
# Lead 追加（backfill 幂等缺陷后）：占位行不重复 + VERIFIED=0 时学生 0 命中
# =========================================================================== #
def test_backfill_placeholders_are_idempotent(tmp_path):
    """同一 (asset_id, point) 的 NEEDS_REVIEW 占位行不重复。

    Lead 复现：A 初版 backfill 两次连跑 rows 4069→8138（NULL 主键不去重）。
    这里用 A 的真实 backfill 脚本对夹具库连跑两次，断言：
      * 第二次 kps_need_review_inserted_this_run == 0；
      * NEEDS_REVIEW 行数 == knowledge_points 行数（每条知识恰好一个占位）；
      * kps_rows_now 两次相同（幂等）。
    """
    import importlib.util

    db = str(tmp_path / "backfill.db")
    _build_shared_asset_db(db, with_sources_table=False)  # 表缺失 = backfill 前
    script = os.path.join(REPO_ROOT, "scripts", "library", "backfill_kp_sources.py")
    spec = importlib.util.spec_from_file_location("c_backfill_under_test", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    first = mod.backfill(db)
    second = mod.backfill(db)
    kp_total = first["knowledge_points_total"]
    assert second["kps_need_review_inserted_this_run"] == 0, (
        "backfill 第二次连跑又插入了占位行（不幂等）: %r" % second)
    assert first["kps_rows_now"] == second["kps_rows_now"], (
        "两次连跑后来源表总行数变化（NULL 主键不去重）: %r -> %r" % (first, second))
    assert second["kps_needs_review_now"] == kp_total, (
        "NEEDS_REVIEW 占位行数应等于 knowledge_points 行数 %d，实际 %d"
        % (kp_total, second["kps_needs_review_now"]))
    assert second["kps_needs_review_with_doc_id"] == 0, (
        "NEEDS_REVIEW 历史占位行不得自带 doc_id（否则会被误当真实来源）")


def test_verified_zero_means_student_kp_entrypoints_all_zero(tmp_path):
    """VERIFIED=0（纯 backfill 历史库）：学生知识点入口 0 行，stats 计数=0。"""
    from src.api.library_api import LibraryHandlers

    db = str(tmp_path / "verified_zero.db")
    _build_shared_asset_db(db, with_sources_table=False)
    import importlib.util
    script = os.path.join(REPO_ROOT, "scripts", "library", "backfill_kp_sources.py")
    spec = importlib.util.spec_from_file_location("c_backfill_vz", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    counts = mod.backfill(db)
    assert counts["kps_verified_now"] == 0, "前置条件：本库没有任何 VERIFIED 来源行"

    lib = Library(db)
    try:
        for scope in (_scope_a(), _scope_b(),
                      MaterialScope(course_codes=(COURSE_A, COURSE_B))):
            assert lib.top_knowledge_points(50, material_scope=scope) == [], (
                "VERIFIED=0 时 top_knowledge_points 必须 0 行（不得回退 occurrences）")
        d = lib.asset(SHARED_ASSET, material_scope=_scope_a())
        assert d is None or KP_ONLY_B not in d["knowledge_points"], (
            "VERIFIED=0 时 asset 详情不得回显任何历史 NEEDS_REVIEW 知识点")
    finally:
        lib.close()

    h = LibraryHandlers(db_path=db, scope_resolver=lambda _ctx: _scope_a())
    status, payload = h.dispatch("GET", "/api/library/stats", {}, _teacher_ctx(), {})
    assert status == 200
    assert payload["stats"]["knowledge_points"] == 0, (
        "VERIFIED=0 时 /api/library/stats 的 kp 计数必须为 0（学生不公开口径）: %r"
        % payload["stats"])
    status, kp_payload = h.dispatch("GET", "/api/library/knowledge-points",
                                    {"limit": 50}, _teacher_ctx(), {})
    assert status == 200
    assert kp_payload["knowledge_points"] == [], (
        "VERIFIED=0 时 knowledge-points 端点必须返回 0 条: %r"
        % kp_payload["knowledge_points"])
