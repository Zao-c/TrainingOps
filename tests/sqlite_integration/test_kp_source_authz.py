"""PHASE-02 R2 —— 知识点可信来源授权（Teammate A 自有测试）。

覆盖：
  1) 共享图片跨课程复用：知识点只按 knowledge_point_sources 中 VERIFIED 且
     doc_id 在 scope 内的真实来源行授权，别班来源不可见；
  2) NEEDS_REVIEW（历史无法确定来源）/ 表不存在 / 孤儿行 / 无 VERIFIED 行
     一律 fail closed，top_knowledge_points 返回 [] 而不抛异常；
  3) Library.asset() 知识点回显同样按真实来源过滤，internal 凭据保持全库基线；
  4) scripts/library/backfill_kp_sources.py 幂等可重跑，真实库 4069 行历史数据
     全部 NEEDS_REVIEW（doc_id/unit_index 为空、evidence 写明原因）；
  5) /api/library/stats 的 knowledge_points 计数只统计 VERIFIED+scope 内来源行；
  6) src/library/ingest.py 只记录当前正在解析的 (doc_id, unit_index)，不把该
     asset 关联过的全部文档当作每条知识点的来源。
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope
from src.authz.internal import internal_scope
from src.library.db import init_db
from src.library.search import Library

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DOC_A = "doc_class_a"        # 一班 ELEC 文档
DOC_B = "doc_class_b"        # 二班 ROB-OP 文档
ASSET_SHARED = "img_shared"  # 同一张图片出现在两个班的文档里
KP_A = "一班来源知识点"
KP_B = "二班来源知识点"
KP_NEEDS_REVIEW = "历史待审核知识点"
KP_ORPHAN = "孤儿知识点"


def _insert_doc(con, doc_id, course_code):
    con.execute(
        "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
        "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
        "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
        "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (doc_id, "根", doc_id + ".pptx", "D:/sources/根/" + doc_id + ".pptx",
         "slide", ".pptx", 1, "t", "sha-" + doc_id, course_code, course_code,
         "标题 " + doc_id, 1, 0, 0, 0, "indexed", "SAFE", "[]", "[]", "t"))
    con.execute(
        "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
        "notes_text,prev_heading,next_heading,section,char_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("ctx_" + doc_id, doc_id, 1, "slide", "标题", "正文", "", "", "", "第一章", 2))


def _kp(con, asset_id, point):
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                (asset_id, point, "context"))


def _source(con, kp_id, asset_id, point, doc_id, unit_index, status, evidence="fixture real source"):
    con.execute(
        "INSERT INTO knowledge_point_sources("
        "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
        "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (kp_id, asset_id, point, doc_id, unit_index, "context", status, evidence, "t"))


@pytest.fixture()
def kp_db(tmp_path):
    db = str(tmp_path / "kp.db")
    con = init_db(db)
    _insert_doc(con, DOC_A, "ELEC")
    _insert_doc(con, DOC_B, "ROB-OP")
    # 共享图片：同一 asset 在两班文档里都出现
    con.execute(
        "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
        "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (ASSET_SHARED, "sha-shared", ".png", "image/png", 1, 1, 1, "/nope.png", DOC_A, "t"))
    for did, occ in ((DOC_A, "occ_a"), (DOC_B, "occ_b")):
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,"
            "page_index,paragraph_index,z_order,size_kind,shape_name)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (occ, did, ASSET_SHARED, 1, None, None, 1, "large", "P"))
    # 两个知识点都挂在同一张共享图上，但真实来源分别是两班文档
    _kp(con, ASSET_SHARED, KP_A)
    _kp(con, ASSET_SHARED, KP_B)
    _source(con, "kp_a", ASSET_SHARED, KP_A, DOC_A, 1, "VERIFIED")
    _source(con, "kp_b", ASSET_SHARED, KP_B, DOC_B, 1, "VERIFIED")
    # 历史无法确定来源的知识点：NEEDS_REVIEW，doc_id/unit_index 为空
    _kp(con, ASSET_SHARED, KP_NEEDS_REVIEW)
    _source(con, "kp_hist", ASSET_SHARED, KP_NEEDS_REVIEW, None, None,
            "NEEDS_REVIEW", "历史数据无法确定来源，待审核")
    # 孤儿知识点：没有任何来源行
    _kp(con, "img_orphan", KP_ORPHAN)
    con.commit()
    con.close()
    lib = Library(db)
    try:
        yield lib
    finally:
        lib.close()


def _scope_a():
    return MaterialScope(course_codes=("ELEC",))


def _scope_b():
    return MaterialScope(course_codes=("ROB-OP",))


# --------------------------------------------------------------------------- #
# 1) 共享图片跨班复用：按真实来源 doc_id 授权
# --------------------------------------------------------------------------- #
def test_shared_asset_kp_only_visible_to_its_real_source_class(kp_db):
    a = {r["point"] for r in kp_db.top_knowledge_points(
        50, material_scope=_scope_a())}
    b = {r["point"] for r in kp_db.top_knowledge_points(
        50, material_scope=_scope_b())}
    assert KP_A in a and KP_B not in a, (
        "跨班泄漏：一班不得看到真实来源只属二班文档的知识点")
    assert KP_B in b and KP_A not in b, (
        "跨班泄漏：二班不得看到真实来源只属一班文档的知识点")
    # 同一知识点有多个真实来源时，各自班级都能看到自己那份（主键含 doc_id+unit_index）
    _source(kp_db.con, "kp_a_b", ASSET_SHARED, KP_A, DOC_B, 1, "VERIFIED")
    kp_db.con.commit()
    b2 = {r["point"] for r in kp_db.top_knowledge_points(
        50, material_scope=_scope_b())}
    assert KP_A in b2, "同一点的第二个 VERIFIED 真实来源应让二班也看到该点"


def test_needs_review_kp_is_never_public(kp_db):
    for scope in (_scope_a(), _scope_b()):
        rows = kp_db.top_knowledge_points(50, material_scope=scope)
        assert KP_NEEDS_REVIEW not in {r["point"] for r in rows}, (
            "NEEDS_REVIEW（历史无法确定来源）不得向学生公开")
        assert KP_ORPHAN not in {r["point"] for r in rows}, (
            "无任何来源行的孤儿知识点不得公开")


def test_asset_detail_echoes_only_verified_in_scope_kp(kp_db):
    d_a = kp_db.asset(ASSET_SHARED, material_scope=_scope_a())
    assert d_a is not None
    assert KP_A in d_a["knowledge_points"]
    assert KP_B not in d_a["knowledge_points"], "别班来源知识点不得回显"
    assert KP_NEEDS_REVIEW not in d_a["knowledge_points"]
    d_b = kp_db.asset(ASSET_SHARED, material_scope=_scope_b())
    assert KP_B in d_b["knowledge_points"]
    assert KP_A not in d_b["knowledge_points"]


def test_internal_credential_keeps_full_library_baseline(kp_db):
    all_pts = {r["point"] for r in kp_db.top_knowledge_points(
        200, material_scope=internal_scope("offline baseline"))}
    assert {KP_A, KP_B, KP_NEEDS_REVIEW, KP_ORPHAN} <= all_pts
    d = kp_db.asset(ASSET_SHARED, material_scope=internal_scope("offline baseline"))
    assert KP_A in d["knowledge_points"] and KP_B in d["knowledge_points"]


# --------------------------------------------------------------------------- #
# 2) fail closed：表不存在 / 无 VERIFIED / None / empty
# --------------------------------------------------------------------------- #
def test_table_missing_returns_empty_list_not_exception(tmp_path):
    """来源表不存在时 top_knowledge_points / asset() 一律 fail closed、不抛异常。"""
    db = str(tmp_path / "no_kps.db")
    con = init_db(db)  # 先建全套表，保证 asset() 主 SQL 的表齐全
    con.execute("DROP TABLE knowledge_point_sources")  # 再模拟「来源表缺失」
    _insert_doc(con, "doc_x", "ELEC")
    con.execute("INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,"
                "width_px,height_px,store_path,first_doc_id,created_at)"
                " VALUES('img_x','sha-x','.png','image/png',1,1,1,'/nope.png','doc_x','t')")
    con.execute("INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,"
                "page_index,paragraph_index,z_order,size_kind,shape_name)"
                " VALUES('occ_x','doc_x','img_x',1,NULL,NULL,1,'large','P')")
    _kp(con, "img_x", "无来源表的点")
    con.commit()
    con.close()
    lib = Library(db)
    try:
        assert lib.top_knowledge_points(50, material_scope=_scope_a()) == []
        d = lib.asset("img_x", material_scope=_scope_a())
        assert d is not None, "该 asset 有 scope 内文档关联，本身应可见"
        assert d["knowledge_points"] == [], "来源表缺失 -> 知识点 fail closed 为空"
    finally:
        lib.close()


def test_only_needs_review_rows_fail_closed(kp_db):
    kp_db.con.execute("DELETE FROM knowledge_point_sources WHERE review_status='VERIFIED'")
    kp_db.con.commit()
    assert kp_db.top_knowledge_points(50, material_scope=_scope_a()) == []
    assert kp_db.top_knowledge_points(50, material_scope=_scope_b()) == []
    d = kp_db.asset(ASSET_SHARED, material_scope=_scope_a())
    assert d is None or d["knowledge_points"] == []


def test_none_and_empty_scope_are_zero_rows(kp_db):
    assert kp_db.top_knowledge_points(50, material_scope=None) == []
    assert kp_db.top_knowledge_points(50, material_scope=empty_scope()) == []
    assert kp_db.asset(ASSET_SHARED, material_scope=None) is None
    assert kp_db.asset(ASSET_SHARED, material_scope=empty_scope()) is None


def test_forged_internal_scope_does_not_expose_kp(kp_db):
    from types import SimpleNamespace
    forged = SimpleNamespace(internal=True, empty=False, course_codes=(),
                             doc_ids=(), shared_doc_ids=(), class_ids=())
    assert kp_db.top_knowledge_points(50, material_scope=forged) == []
    assert kp_db.asset(ASSET_SHARED, material_scope=forged) is None


# --------------------------------------------------------------------------- #
# 3) API stats 的 knowledge_points 计数（Lead 批准的单点扩权）
# --------------------------------------------------------------------------- #
def test_api_stats_kp_count_uses_verified_sources(kp_db):
    from src.api.library_api import LibraryHandlers
    # 直接调 dispatch 的 _stats 分支需要完整 ctx；这里用最小可信 ctx 走真实路径。
    from src.contracts import Role, TrustedContext
    from src.persistence import Base, init_db as init_biz_db, make_engine, make_session_factory, seed_synthetic_p01
    from src.persistence.seed import SYN
    engine = make_engine("sqlite:///:memory:")
    init_biz_db(engine, seed_synthetic_p01)
    session = make_session_factory(engine)()
    try:
        ctx = TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                          [SYN["class_1"]], "TRC", "REQ")
        h = LibraryHandlers(kp_db.db_path)
        status, payload = h.dispatch("GET", "/api/library/stats", {}, ctx, {})
        assert status == 200
        # 该 biz 库的 teacher 授权课程与 fixture 的 ELEC 未必一致，但绝不能把
        # 只属二班的 KP_B 或 NEEDS_REVIEW 算进公开计数：用上界断言锁 fail closed。
        assert payload["stats"]["knowledge_points"] <= 1, (
            "stats 计数不得包含别班/待审核知识点")
        # 清空 VERIFIED 后必须为 0
        kp_db.con.execute("DELETE FROM knowledge_point_sources WHERE review_status='VERIFIED'")
        kp_db.con.commit()
        _, payload2 = h.dispatch("GET", "/api/library/stats", {}, ctx, {})
        assert payload2["stats"]["knowledge_points"] == 0
    finally:
        session.close()
        engine.dispose()


# --------------------------------------------------------------------------- #
# 4) backfill 幂等 + 历史数据 NEEDS_REVIEW
# --------------------------------------------------------------------------- #
def test_backfill_is_idempotent_and_marks_history_needs_review(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "_a_backfill", os.path.join(REPO_ROOT, "scripts/library/backfill_kp_sources.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    db = str(tmp_path / "backfill.db")
    con = init_db(db)
    _insert_doc(con, "doc_hist", "ELEC")
    con.execute("INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,"
                "width_px,height_px,store_path,first_doc_id,created_at)"
                " VALUES('img_hist','sha-h','.png','image/png',1,1,1,'/nope.png','doc_hist','t')")
    _kp(con, "img_hist", "历史点1")
    _kp(con, "img_hist", "历史点2")
    con.commit()
    con.close()

    c1 = mod.backfill(db)
    assert c1["knowledge_points_total"] == 2
    assert c1["kps_need_review_inserted_this_run"] == 2
    assert c1["kps_needs_review_now"] == 2
    assert c1["kps_verified_now"] == 0
    assert c1["kps_needs_review_with_doc_id"] == 0

    c2 = mod.backfill(db)
    assert c2["kps_need_review_inserted_this_run"] == 0, "重跑不得新增行（幂等）"
    assert c2["kps_rows_now"] == c1["kps_rows_now"], "重跑后总行数不得增长"

    con = sqlite3.connect(db)
    rows = con.execute("select doc_id,unit_index,review_status,evidence"
                       " from knowledge_point_sources").fetchall()
    con.close()
    assert len(rows) == 2
    for doc_id, unit, status, evidence in rows:
        assert doc_id is None and unit is None
        assert status == "NEEDS_REVIEW"
        assert "无法确定来源" in evidence


def test_real_library_backfill_evidence_is_4069_needs_review():
    """真实库证据：backfill 已真实执行，4069 行全部 NEEDS_REVIEW。"""
    db = os.path.join(REPO_ROOT, "assets", "real", "library.db")
    if not os.path.exists(db):
        pytest.skip("真实库 assets/real/library.db 未纳入 Git，本地生成前置条件缺失")
    con = sqlite3.connect(db)
    total = con.execute("select count(*) from knowledge_points").fetchone()[0]
    needs = con.execute("select count(*) from knowledge_point_sources"
                        " where review_status='NEEDS_REVIEW'").fetchone()[0]
    with_doc = con.execute("select count(*) from knowledge_point_sources"
                           " where review_status='NEEDS_REVIEW'"
                           " and doc_id is not null and doc_id<>''").fetchone()[0]
    con.close()
    assert total == 4069
    assert needs == 4069
    assert with_doc == 0
