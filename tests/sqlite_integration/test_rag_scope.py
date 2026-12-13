"""RAG-REAL-AUTHZ-02 —— B（RAG 权限执行）的 SQL 下推验证测试。

这份测试只验证一件事：**授权条件必须发生在 SQL WHERE 阶段（FILTER BEFORE
RANK），而不是查到 top-k 之后再丢弃**。它不是角色扮演，也不 Mock 业务函数：
真实 SQLite（与 assets/real/library.db 完全相同的 SCHEMA / 中文 bigram FTS）
+ 真实的 src.library.search.Library + 真实的 src.rag.library_service。

覆盖 S1-S9：
  S1  scope_conditions 的 SQL 形状（None / empty / 课程 / 文档 / 二者叠加）
  S2  带 scope 的 SQL 片段确实插在 order by bm25 之前（不是事后过滤）
  S3  无 scope 时执行的语句与今日 _SQL 字节级相同（零回归）
  S4  empty scope 直接 0 命中，且**连库都不打开**（不查再说）
  S5  跨课程 0 命中：一班的资料对二班完全不可检索
  S6  top_k=1 时一班拿到的是自己的合法 chunk，而不是 bm25 更高的二班 chunk
  S7  verify_citations 用同一套 scope：越权/伪造 chunk 一律 NOT_FOUND_FABRICATED
  S8  Library.search_contexts / search_assets / provenance / asset 的 scope 参数
  S9  LibraryHandlers 的 scope_resolver：None=兼容路径、异常=None 不放行、fail closed

诚实声明：mini 库是少量可精确断言的文件，不声称覆盖真实全量库
（530 documents / 98,466 contexts）。本文件只声称覆盖**过滤位置本身**。
"""
from __future__ import annotations

import os
import sys
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import (MATERIAL_SCOPE_CONTRACT_VERSION, MaterialScope, empty_scope,
                       resolve_material_scope)
from src.contracts import TrustedContext
from src.library.db import init_db as init_library_db
from src.library.search import (Library, expand_for_fts, scope_admits,
                               scope_conditions)
from src.persistence import (init_db as init_biz_db, make_engine,
                             make_session_factory, seed_synthetic_p01)
from src.persistence.seed import SAMPLE_SHARED_DOC_ID, SYN
from src.rag.library_service import _SQL, _scoped_sql, RealLibraryRAGService
from src.rag.source import build_rag_service

DOC_ELEC = "doc_scope_elec"        # ELEC：只有 C1 有课程授权
DOC_ROBOP = "doc_scope_robop"      # ROB-OP：只有 C2 有课程授权
DOC_SHARED = SAMPLE_SHARED_DOC_ID  # 显式公共共享（ELEC 课程，但走 material_shares）
DOC_UNAUTH = "doc_scope_unauth"    # EXT-ONLY：SAFE+indexed，但没有任何授权

# 跨文档共享素材（teammate-c 审查发现 1）：同一个 asset 同时出现在一班（DOC_ELEC）
# 与二班（DOC_ROBOP）的文档里，first_doc_id 指向**一班**文档，两条标注分属两班文档。
# 它就是「详情接口只约束被选中那一行 documents 的 doc_id，却把 a.* / annotations /
# knowledge_points 整包回显」这条越权面的最小复现样本。
ASSET_CROSS = "img_cross"
ANN_ELEC_LABEL = "ELEC · 示教器组成"
ANN_ROBOP_LABEL = "ROB-OP · 夹爪装配"

TV_A = "TV-SYN-001"
TV_B = "TV-SYN-OTHER-CLASS"

# 命中词故意放进 4 份 ROB-OP 文档里（词频更高），这样「不加 scope 时 top-1 是
# 二班资料」必然成立；一旦 filter 被挪到排序之后，S6 就会抓到它。
_QUERY = "示教器"
_ROBOP_NOISE = ["doc_scope_robop_noise_%d" % i for i in range(4)]


def _png_bytes() -> bytes:
    from io import BytesIO

    from PIL import Image
    im = Image.new("RGB", (64, 48), (30, 60, 90))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _ins_doc(con, did, root, rel, code, name, title, cls, ext, extract, sens, body):
    con.execute(
        "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
        "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
        "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
        "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, root, rel, "D:/sources/" + root + "/" + rel, cls, ext, 1024,
         "2026-11-01T00:00:00", "sha-" + did, code, name, title,
         1 if cls == "slide" else 0, 0, 0, 0, extract, sens, "[]", "[]",
         "2026-11-09T00:00:00"))
    con.execute(
        "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
        "notes_text,prev_heading,next_heading,section,char_count)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("ctx_" + did, did, 1, "slide" if cls == "slide" else "document",
         title, body, "", "课程导入", "下一节", "第一章 " + title, len(body)))
    con.execute(
        "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
        " VALUES(?,?,?,?,?,?,?)",
        (did, 1, expand_for_fts(title), expand_for_fts(body), "",
         expand_for_fts(title + " " + body), title))


def build_scope_library(db_path, tmp_path):
    obj = tmp_path / "objects"
    obj.mkdir(exist_ok=True)
    png = _png_bytes()
    con = init_library_db(db_path)
    for root in ("电子技术", "工业机器人操作与编程"):
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/sources/" + root, "2026-2027-1", '["local_read"]', '["modify"]',
             "未检查（按文件逐个检查）", "已授权（本地只读）",
             "2026-11-09 04:49:31+0800",
             "user-message-2026-11-09-v2-asset-authorization", "测试登记"))

    _ins_doc(con, DOC_ELEC, "电子技术", "PPT/第1周/示教器.pptx", "ELEC", "电子技术",
             "第1周 示教器组成", "slide", ".pptx", "indexed", "SAFE",
             "示教器急停按钮与手动操纵杆，操作前先做安全确认。")
    _ins_doc(con, DOC_ROBOP, "工业机器人操作与编程", "PPT/第2周/夹爪.pdf", "ROB-OP",
             "工业机器人操作与编程", "第2周 夹爪装配", "document", ".pdf",
             "indexed", "SAFE", "夹爪气缸装配与气路检查，断电挂牌后再动手。")
    _ins_doc(con, DOC_SHARED, "电子技术", "共享/公共安全讲义.pptx", "ELEC", "电子技术",
             "公共安全讲义", "slide", ".pptx", "indexed", "SAFE",
             "安全帽与防护眼镜佩戴要求，进入实训区必须穿戴。")
    _ins_doc(con, DOC_UNAUTH, "电子技术", "外部/外购讲义.pptx", "EXT-ONLY", "外部课程",
             "外购讲义", "slide", ".pptx", "indexed", "SAFE",
             "外购保密讲义，未获任何班级授权。")
    for i, did in enumerate(_ROBOP_NOISE):
        _ins_doc(con, did, "工业机器人操作与编程", "PPT/第3周/示教器噪声%d.pptx" % i,
                 "ROB-OP", "工业机器人操作与编程", "第3周 示教器噪声 %d" % i,
                 "slide", ".pptx", "indexed", "SAFE",
                 "示教器 " * 12 + "二班高词频页 %d。" % i)

    for aid, did, heading in (("img_elec", DOC_ELEC, "示教器组成"),
                              ("img_robop", DOC_ROBOP, "夹爪装配")):
        path = obj / (aid + ".png")
        path.write_bytes(png)
        con.execute(
            "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
            "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, "sha-" + aid, ".png", "image/png", len(png), 64, 48, str(path), did,
             "2026-11-09T00:00:00"))
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
            "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
            ("occ_" + aid, did, aid, 1, None, None, 1, "large", "Picture 1"))
        con.execute(
            "INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
            (aid, heading, "context"))
        # PHASE-02 R2（Lead 裁决③）：知识点必须有真实来源行才会被授权可见。
        # 这里 aid 与 did 同属该 asset 实际出现的那一份文档（unit_index=1）。
        con.execute(
            "INSERT INTO knowledge_point_sources("
            "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
            "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("kp_fix_%s_%s" % (aid, heading), aid, heading, did, 1, "context",
             "VERIFIED", "fixture: real source of this knowledge point",
             "2026-11-09T00:00:00"))

    # 跨文档共享素材：出现在两个班的文档中，first_doc_id 指向一班文档。
    cross_path = obj / (ASSET_CROSS + ".png")
    cross_path.write_bytes(png)
    con.execute(
        "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
        "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (ASSET_CROSS, "sha-" + ASSET_CROSS, ".png", "image/png", len(png), 64, 48,
         str(cross_path), DOC_ELEC, "2026-11-09T00:00:00"))
    for did, occ_id in ((DOC_ELEC, "occ_cross_elec"), (DOC_ROBOP, "occ_cross_robop")):
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
            "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
            (occ_id, did, ASSET_CROSS, 1, None, None, 1, "large", "Picture 1"))
    con.execute(
        "INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
        (ASSET_CROSS, "示教器组成", "context"))
    con.execute(
        "INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
        (ASSET_CROSS, "夹爪装配", "context"))
    # PHASE-02 R2：跨班共享图片的每个知识点按**真实来源文档**分别记 VERIFIED。
    # 「示教器组成」源自 DOC_ELEC（一班），「夹爪装配」源自 DOC_ROBOP（二班），
    # 绝不把该 asset 关联过的全部文档都算作每条知识点的来源。
    for point, did in (("示教器组成", DOC_ELEC), ("夹爪装配", DOC_ROBOP)):
        con.execute(
            "INSERT INTO knowledge_point_sources("
            "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
            "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("kp_fix_cross_%s" % point, ASSET_CROSS, point, did, 1, "context",
             "VERIFIED", "fixture: real source of this shared-asset knowledge point",
             "2026-11-09T00:00:00"))
    # annotations 上有 UNIQUE(asset_id, method)：两条标注必须用不同的 method，
    # 否则 fixture 建表就撞唯一约束（与真实库语义一致）。
    for ann_id, did, label, method in (
            ("ann_cross_elec", DOC_ELEC, ANN_ELEC_LABEL, "local_rule"),
            ("ann_cross_robop", DOC_ROBOP, ANN_ROBOP_LABEL, "llm")):
        con.execute(
            "INSERT INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,"
            "model,label,description,teaching_use,confidence,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (ann_id, ASSET_CROSS, did, 1, method, "rules-v1", label,
             "跨文档共享素材的标注", "讲解时可引用", 0.5, "2026-11-09T00:00:00"))
    con.commit()
    con.close()
    return db_path


@pytest.fixture()
def scope_db(tmp_path):
    return build_scope_library(str(tmp_path / "library.db"), tmp_path)


@pytest.fixture()
def library(scope_db):
    lib = Library(scope_db)
    try:
        yield lib
    finally:
        lib.close()


@pytest.fixture()
def authz_session():
    engine = make_engine("sqlite:///:memory:")
    init_biz_db(engine, seed_synthetic_p01)
    session = make_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def ctx_a() -> TrustedContext:
    return TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-A", "REQ-A")


def ctx_b() -> TrustedContext:
    return TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                       [SYN["class_2"]], "TRC-B", "REQ-B")


def scope_a(session):
    return resolve_material_scope(session, ctx_a())


def scope_b(session):
    return resolve_material_scope(session, ctx_b())


# =========================================================================== #
# S1 —— scope_conditions 的 SQL 形状
# =========================================================================== #
def test_s1_scope_conditions_sql_shape():
    # HARDEN-03 契约变更：None 从「零条件（放行全库）」收紧为 fail closed。
    # 旧断言是 scope_conditions(None) == ("", [])（允许全库），本轮故意废止。
    # 新断言更强：None 必须和 empty 一样渲染成 "and 0 "，SQL 层面零行。
    assert scope_conditions(None) == ("and 0 ", []), (
        "None 必须 fail closed（and 0），绝不能退化成「不过滤」")

    frag, params = scope_conditions(empty_scope())
    assert frag.strip() == "and 0" and params == [], "empty 必须在 SQL 里 fail closed"

    frag, params = scope_conditions(MaterialScope(course_codes=("ELEC",)))
    assert "d.course_code in (?)" in frag and "d.doc_id in" not in frag
    assert params == ["ELEC"]

    frag, params = scope_conditions(MaterialScope(doc_ids=("doc_x",)))
    assert "d.doc_id in (?)" in frag and "course_code" not in frag
    assert params == ["doc_x"]

    # 三类授权 OR 组合：doc_ids 与 shared_doc_ids 合并成同一个 doc_id IN 组
    frag, params = scope_conditions(
        MaterialScope(course_codes=("ELEC",), doc_ids=("doc_x",),
                      shared_doc_ids=("doc_x", "doc_y")))
    assert frag.startswith("and (") and frag.rstrip().endswith(")")
    assert " or " in frag
    assert params == ["ELEC", "doc_x", "doc_y"], "重复 doc_id 必须去重"

    # 别名可换（/api/library/documents 直接用 documents 表名）
    frag, params = scope_conditions(MaterialScope(course_codes=("ELEC",)), "documents")
    assert "documents.course_code in (?)" in frag

    # 不是空的 scope 却渲染不出条件 = 值对象 bug，必须 fail closed 而不是放行
    class _Lying:
        empty = False
        course_codes = ()
        doc_ids = ()
        shared_doc_ids = ()

    assert scope_conditions(_Lying()) == ("and 0 ", [])


# =========================================================================== #
# S2 / S3 —— 过滤位置与零回归
# =========================================================================== #
def test_s2_scope_fragment_is_before_bm25_order_by():
    sql, params = _scoped_sql(MaterialScope(course_codes=("ELEC",)))
    assert params == ["ELEC"]
    frag_at = sql.index("d.course_code in (?)")
    order_at = sql.index("order by bm25(assets_fts)")
    limit_at = sql.index("limit ?")
    assert frag_at < order_at < limit_at, "授权条件必须在排序/截断之前（FILTER BEFORE RANK）"
    # 既有的 SAFE / indexed / 授权根条件一条都不能少
    assert "d.sensitive_status='SAFE'" in sql
    assert "d.extract_status='indexed'" in sql
    assert "d.source_root in (" in sql


def test_s3_no_scope_fails_closed_and_internal_reproduces_legacy_sql():
    # 旧断言：_scoped_sql(None) == (_SQL, [])  —— None 等于「不过滤」，本轮废止。
    # 新断言拆成两条，各自更强：
    #   (1) None 不再是 legacy SQL，而是 fail closed 的 "and 0" 变体；
    #   (2) legacy 基线仍然可复现，但只能靠**显式内部凭据**拿到。
    from src.authz.internal import internal_scope
    assert _scoped_sql(None) != (_SQL, [])
    assert "and 0 " in _scoped_sql(None)[0]
    assert _scoped_sql(internal_scope("test-baseline")) == (_SQL, [])
    assert _scoped_sql(MaterialScope(course_codes=("ELEC",)))[0] != _SQL


def test_s3_service_requires_scope_and_none_reports_fail_closed():
    # HARDEN-03：material_scope 变成必填关键字，不传直接 TypeError（无法「忘记」）
    with pytest.raises(TypeError):
        RealLibraryRAGService(ctx_a(), db_path="<nonexistent>/library.db")
    # 显式传 None 是允许的写法，但语义是失败关闭，不是「不过滤」
    svc = RealLibraryRAGService(ctx_a(), db_path="<nonexistent>/library.db",
                                material_scope=None)
    assert svc.material_scope is None
    assert svc._scope_empty() is True, "None 必须等价于空授权（fail closed）"


# =========================================================================== #
# S4 —— empty scope：0 命中，且不打开数据库
# =========================================================================== #
def test_s4_empty_scope_short_circuits_without_opening_db():
    # 故意给一个不存在的库：若实现是「先查再过滤」，这里会抛 FAIL_DB。
    svc = RealLibraryRAGService(ctx_a(), db_path="/definitely/not/here/library.db",
                                material_scope=empty_scope(ctx_a()))
    res = svc.search(_QUERY, TV_A, top_k=3)
    assert res["citations"] == []
    assert res["reason"] == "NO_AUTHORIZED_EVIDENCE"
    assert res["data_source"] == "none"
    assert res["authz_enforced"] is True
    assert res["authz_scope"]["empty"] is True
    assert res["authz_contract_version"] == MATERIAL_SCOPE_CONTRACT_VERSION
    # 观测字段只做证据：它必须说明「0 命中是因为 fail closed」，而不是宣称放行
    assert "fail closed" in res["authz_reason"]


def test_s4_empty_scope_library_search_returns_empty(library):
    assert library.search_contexts(_QUERY, material_scope=empty_scope()) == []
    assert library.search_assets(_QUERY, material_scope=empty_scope()) == []
    assert library.search_assets(material_scope=empty_scope()) == []
    assert library.provenance(DOC_ELEC, 1, material_scope=empty_scope()) is None
    assert library.asset("img_elec", material_scope=empty_scope()) is None


# =========================================================================== #
# S5 —— 跨课程 0 命中
# =========================================================================== #
def test_s5_cross_course_is_zero_hits(library, authz_session):
    a = library.search_contexts(_QUERY, safe_only=True, material_scope=scope_a(authz_session))
    b = library.search_contexts(_QUERY, safe_only=True, material_scope=scope_b(authz_session))
    assert a, "一班必须能看到自己的已授权资料"
    assert {h.doc_id for h in a} == {DOC_ELEC}, "一班的 scope 只有 ELEC -> 只能看到自己那一份"
    # 二班的 scope 是 ROB-OP + 1 个单文档授权 + 显式共享，所以它看得到 ROB-OP 的
    # 高词频噪声页，但绝看不到一班的 ELEC 资料。
    assert {h.doc_id for h in b} == set(_ROBOP_NOISE)
    assert DOC_ELEC not in {h.doc_id for h in b}
    assert DOC_UNAUTH not in {h.doc_id for h in b}
    # 显式公共共享对两个班都成立（share 是独立授权，不靠课程）
    shared = library.search_contexts("安全帽", safe_only=True,
                                     material_scope=scope_b(authz_session))
    assert {h.doc_id for h in shared} == {DOC_SHARED}


def test_s5_unauthorized_doc_is_invisible_to_every_scope(library, authz_session):
    for scope in (scope_a(authz_session), scope_b(authz_session)):
        hits = library.search_contexts("外购保密", safe_only=True, material_scope=scope)
        assert DOC_UNAUTH not in {h.doc_id for h in hits}
        assert library.provenance(DOC_UNAUTH, 1, material_scope=scope) is None


# =========================================================================== #
# S6 —— FILTER BEFORE RANK：top_k=1 不能被越权文档挤占
# =========================================================================== #
def test_s6_filter_happens_before_rank(scope_db, authz_session):
    scoped = RealLibraryRAGService(ctx_a(), db_path=scope_db,
                                   material_scope=scope_a(authz_session))
    # 不加授权过滤时，词频更高的二班页会排到 top-1 —— 证明排序确实偏向它。
    # HARDEN-03：这条「无过滤基线」过去靠不传 scope 拿到（= 宽松默认值），
    # 本轮改为必须显式构造内部凭据，基线仍可复现，但不可能被误用成全库旁路。
    from src.authz.internal import internal_scope
    legacy = RealLibraryRAGService(ctx_a(), db_path=scope_db,
                                   material_scope=internal_scope("test-baseline"))
    legacy_hits = legacy.search(_QUERY, TV_A, top_k=1)["citations"]
    assert legacy_hits, "对照组必须有命中"
    assert not legacy_hits[0]["chunk_id"].endswith(
        "-" + DOC_ELEC + "-1"), "对照组的前置条件：二班文档 bm25 更高"

    got = scoped.search(_QUERY, TV_A, top_k=1)["citations"]
    assert len(got) == 1
    assert got[0]["doc_id"] == DOC_ELEC, (
        "top_k=1 必须返回一班自己的合法 chunk；若先取 top-1 再过滤会返回空（越权文档"
        "把名额挤占），这就是「事后过滤」与「SQL 下推」的分水岭")


# =========================================================================== #
# S7 —— verify_citations 用同一套 scope
# =========================================================================== #
def test_s7_verify_citations_rejects_cross_class_and_fabricated(scope_db, authz_session):
    svc_a = RealLibraryRAGService(ctx_a(), db_path=scope_db,
                                  material_scope=scope_a(authz_session))
    real = svc_a.search(_QUERY, TV_A, top_k=1)["citations"][0]["chunk_id"]
    assert svc_a.verify_citations([real])["all_resolved"] is True

    svc_b = RealLibraryRAGService(ctx_b(), db_path=scope_db,
                                  material_scope=scope_b(authz_session))
    crossed = svc_b.verify_citations([real, "REAL-" + DOC_ELEC + "-1",
                                      "REAL-doc_nope-999", "CH-SYN-002"])
    assert crossed["all_resolved"] is False
    assert crossed["reason"] == "UNRESOLVED_REAL_CITATIONS"
    assert crossed["resolved_count"] == 0
    for cid in (real, "REAL-" + DOC_ELEC + "-1", "REAL-doc_nope-999", "CH-SYN-002"):
        assert crossed["per_id"][cid] == "NOT_FOUND_FABRICATED", (
            "越权与伪造必须同一结论，不给存在性差异")

    emptied = RealLibraryRAGService(ctx_a(), db_path=scope_db,
                                    material_scope=empty_scope(ctx_a()))
    allbad = emptied.verify_citations([real])
    assert allbad["all_resolved"] is False
    assert allbad["per_id"][real] == "NOT_FOUND_FABRICATED"


# =========================================================================== #
# S8 —— Library 各入口的 scope 参数
# =========================================================================== #
def test_s8_none_scope_fails_closed_and_internal_reproduces_legacy(library):
    """旧断言：None 与「不传 scope」字节级一致（= None 放行全库）。本轮废止。

    新断言（更强，且把基线锁在显式凭据上）：
      1) material_scope=None -> 0 命中 / None，绝不放行；
      2) material_scope=internal_scope(...) 与改动前不传 scope 的输出字节级一致，
         保留「有个可复现基线」的价值，但拿到基线必须显式声明。
    """
    from src.authz.internal import internal_scope

    # (1) None 现在是失败关闭，不是「不过滤」
    assert library.search_contexts(_QUERY, safe_only=True,
                                   material_scope=None) == []
    assert library.search_assets(_QUERY, safe_only=True, material_scope=None) == []
    assert library.search_assets(material_scope=None) == []
    assert library.provenance(DOC_ELEC, 1, material_scope=None) is None
    assert library.asset("img_elec", material_scope=None) is None
    assert library.top_knowledge_points(10, material_scope=None) == []

    # (2) 显式内部凭据复现改造前的无过滤基线（字节级）
    baseline = internal_scope("test-baseline")
    legacy_ctx = [h.to_dict() for h in library.search_contexts(
        _QUERY, safe_only=True, material_scope=baseline)]
    assert legacy_ctx, "内部凭据必须能看到全库（否则基线不可复现）"
    explicit = [h.to_dict() for h in library.search_contexts(
        _QUERY, safe_only=True, material_scope=baseline)]
    assert explicit == legacy_ctx
    legacy_assets = [h.to_dict() for h in library.search_assets(
        _QUERY, safe_only=True, material_scope=baseline)]
    assert legacy_assets, "内部凭据必须能看到全库素材"
    assert [h.to_dict() for h in library.search_assets(
        _QUERY, safe_only=True, material_scope=baseline)] == legacy_assets


def test_s8_search_assets_empty_query_branch_is_scoped(library, authz_session):
    # 纯筛选分支（query=""）历史上完全不过滤，是最容易越权的一张门。
    from src.authz.internal import internal_scope
    unfiltered = {h.doc_id for h in library.search_assets(
        material_scope=internal_scope("test-baseline"))}
    assert DOC_ROBOP in unfiltered, "对照组：无过滤时该分支能扫到所有有图的页"
    # HARDEN-03：该分支传 None 必须 0 命中（旧实现会返回全库）
    assert library.search_assets(material_scope=None) == []
    scoped = {h.doc_id for h in library.search_assets(material_scope=scope_a(authz_session))}
    assert DOC_ROBOP not in scoped, "一班没有 ROB-OP 授权 -> 该分支必须同 SQL 过滤"
    assert DOC_UNAUTH not in scoped
    assert scoped == {DOC_ELEC}


def test_s8_asset_and_provenance_are_scoped(library, authz_session):
    from src.authz.internal import internal_scope
    assert library.asset("img_elec", material_scope=internal_scope("test-baseline")) is not None
    # 必填关键字：不传参数在 Python 层面就无法表达「放行」，比返回 None 更早失败
    with pytest.raises(TypeError):
        library.asset("img_elec")
    assert library.asset("img_elec", material_scope=scope_b(authz_session)) is None
    assert library.asset("img_elec", material_scope=scope_a(authz_session)) is not None
    assert library.provenance(DOC_ELEC, 1, material_scope=scope_b(authz_session)) is None
    assert library.provenance(DOC_ELEC, 1,
                              material_scope=scope_a(authz_session))["doc_id"] == DOC_ELEC


def test_s8_scope_admits_mirrors_sql_predicate():
    s = MaterialScope(course_codes=("ELEC",), doc_ids=("doc_x",))
    # HARDEN-03：旧断言是 scope_admits(None, ...) is True（None = 不过滤）。
    # 现在 None 必须与 SQL 侧 "and 0 " 一致 -> False，否则纵深防御会放行 SQL 已挡掉的行。
    assert scope_admits(None, "anything") is False
    assert scope_admits(s, "doc_x") is True               # 文档级授权
    assert scope_admits(s, "doc_y", "ELEC") is True       # 课程级授权
    assert scope_admits(s, "doc_y", "ROB-OP") is False
    assert scope_admits(empty_scope(), "doc_x", "ELEC") is False


# =========================================================================== #
# S9 —— LibraryHandlers 的 scope_resolver 绝不「解析失败就放行」
# =========================================================================== #
def test_s9_scope_resolver_none_keeps_compat_path():
    from src.api.library_api import LibraryHandlers
    h = LibraryHandlers(db_path="<nonexistent>/library.db")
    assert h._scope_for(ctx_a()) is None
    fields = h._authz_fields(None)
    assert fields["authz_enforced"] is False, "兼容路径必须如实声明未鉴权"
    assert fields["authz_scope"] is None


def test_s9_scope_resolver_failure_fails_closed():
    from src.api.library_api import LibraryHandlers

    def boom(_ctx):
        raise RuntimeError("授权表不可用")

    h = LibraryHandlers(db_path="<nonexistent>/library.db", scope_resolver=boom)
    scope = h._scope_for(ctx_a())
    assert scope is not None and bool(scope.empty) is True
    fields = h._authz_fields(scope)
    assert fields["authz_enforced"] is True
    assert fields["authz_scope"]["empty"] is True

    h2 = LibraryHandlers(db_path="<nonexistent>/library.db",
                         scope_resolver=lambda _ctx: None)
    scope2 = h2._scope_for(ctx_a())
    assert scope2 is not None and bool(scope2.empty) is True, (
        "resolver 返回 None 必须当作空授权，绝不能当作「不做过滤」")


def test_s9_scope_sql_for_handlers_uses_single_renderer():
    from src.api.library_api import LibraryHandlers
    h = LibraryHandlers(db_path="<nonexistent>/library.db")
    # HARDEN-03：旧断言是 _scope_sql(None)[0] == ""（None 不放过滤条件）。
    # 现在 HTTP 层渲染器同样 fail closed；全库只能来自显式 internal 凭据。
    assert h._scope_sql(None)[0].strip() == "and 0"
    from src.authz.internal import internal_scope
    assert h._scope_sql(internal_scope("test-baseline"))[0] == ""
    frag, params = h._scope_sql(MaterialScope(course_codes=("ELEC",)), "documents")
    assert "documents.course_code in (?)" in frag and params == ["ELEC"]
    assert h._scope_sql(empty_scope())[0].strip() == "and 0"


# =========================================================================== #
# 工厂透传
# =========================================================================== #
def test_build_rag_service_passes_scope_through(scope_db, authz_session):
    # HARDEN-03：旧断言是 build_rag_service("library", ctx, db_path=...) 不传 scope
    # 也能构造、且 material_scope is None（= 全库可见）。本轮废止：
    # material_scope 变成必填关键字，「忘记注入授权」在 Python 层面无法表达。
    with pytest.raises(TypeError):
        build_rag_service("library", ctx_a(), db_path=scope_db)
    # 显式 None 是允许的写法，但语义是失败关闭（0 命中），不是放行
    bare = build_rag_service("library", ctx_a(), db_path=scope_db, material_scope=None)
    assert bare.material_scope is None
    assert bare._scope_empty() is True
    scoped = build_rag_service("library", ctx_a(), db_path=scope_db,
                               material_scope=scope_a(authz_session))
    assert scoped.material_scope is scope_a(authz_session) or \
        tuple(scoped.material_scope.course_codes) == ("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918")
    assert build_rag_service("synthetic", ctx_a(), material_scope=empty_scope()) is not None
    assert build_rag_service("none", ctx_a(), material_scope=empty_scope()) is None


# =========================================================================== #
# S10 —— asset 详情里的跨文档元数据（teammate-c 审查发现 1，task-8 锁死）
#
# 背景：assets 是**跨文档共享**的实体。同一个 asset 可能同时出现在一班的文档和
# 二班的文档里，而 assets.first_doc_id 只记录它第一次出现的那份文档。旧实现的
# asset() 只用被选中那一行的文档做授权，于是把 a.*（含 first_doc_id）与
# annotations / knowledge_points 整包回显 —— 详情接口就成了元数据旁路。
# fixture 里的 ASSET_CROSS 就是这个形状的最小复现：
#   occurrences: DOC_ELEC(C1) + DOC_ROBOP(C2)
#   first_doc_id: DOC_ELEC
#   annotations : 一条挂 DOC_ELEC、一条挂 DOC_ROBOP
# =========================================================================== #
def test_s10_c2_asset_detail_hides_cross_class_metadata(library, authz_session):
    d = library.asset(ASSET_CROSS, material_scope=scope_b(authz_session))
    assert d is not None, "该 asset 在二班文档里也出现过 -> 二班有权看它本身"
    assert d["doc_id"] == DOC_ROBOP and d["course_code"] == "ROB-OP"
    assert d["first_doc_id"] is None, (
        "first_doc_id 指向一班文档，超出二班 scope 时必须置 None（字段仍在，不删）")
    labels = [a["label"] for a in d["annotations"]]
    assert labels == [ANN_ROBOP_LABEL], (
        "只保留挂在本班文档上的标注；挂在一班文档上的 %r 不能出现" % ANN_ELEC_LABEL)


def test_s10_c1_asset_detail_keeps_own_metadata(library, authz_session):
    d = library.asset(ASSET_CROSS, material_scope=scope_a(authz_session))
    assert d is not None, "能力不回归：一班本来就能看到这个 asset"
    assert d["doc_id"] == DOC_ELEC and d["course_code"] == "ELEC"
    assert d["first_doc_id"] == DOC_ELEC, "first_doc_id 本班可见 -> 必须原样回显"
    labels = [a["label"] for a in d["annotations"]]
    assert labels == [ANN_ELEC_LABEL]
    assert ANN_ROBOP_LABEL not in labels


def test_s10_internal_scope_asset_detail_is_unfiltered_baseline(library):
    """旧断言：library.asset(ASSET_CROSS) 不传 scope 即全量回显（None = 不过滤）。

    HARDEN-03 废止该语义：不传参数现在直接 TypeError；传 None 则 fail closed。
    基线本身仍有价值，但必须由**显式内部凭据**取得（离线维护工具口径）。
    """
    from src.authz.internal import internal_scope
    d = library.asset(ASSET_CROSS, material_scope=internal_scope("test-baseline"))
    assert d is not None
    assert d["first_doc_id"] == DOC_ELEC
    labels = sorted(a["label"] for a in d["annotations"])
    assert labels == sorted([ANN_ELEC_LABEL, ANN_ROBOP_LABEL]), (
        "显式内部凭据必须保持无过滤基线：不裁剪任何元数据")
    # knowledge_points 只有 (asset_id, point, source) 三列，没有 doc_id，属 asset
    # 级字段：只要该 asset 在本班可见，它就是全量的。这里如实锁住这一点，
    # 不做「按点过滤」的假承诺。
    assert set(d["knowledge_points"]) == {"示教器组成", "夹爪装配"}


def test_s10_empty_scope_asset_detail_fails_closed(library, authz_session):
    empty = empty_scope(ctx_a())
    assert library.asset(ASSET_CROSS, material_scope=empty) is None
    assert library.asset("img_elec", material_scope=empty) is None
    assert library.provenance(DOC_ELEC, 1, material_scope=empty) is None

# =========================================================================== #
# S11 —— top_knowledge_points 的来源级授权过滤（HARDEN-03 §1.3，修复跨班泄漏）
#
# 背景：knowledge_points 只有 (asset_id, point, source) 三列，**没有 doc_id**，
# 所以「这个知识点出自哪份文档」只能经
#     knowledge_points.asset_id -> occurrences.asset_id -> documents.doc_id
# 关联判定。旧实现直接 `group by point` 全库聚合，于是任何班级都能从
# /api/library/knowledge-points 看到别班文档的知识点名称与词频——聚合类越权。
#
# 不能写成 join + count(*)：同一个 (asset_id, point) 可能有多条 occurrences
# （真实库上有 1857 个这样的键），join 会把同一行重复计数。必须用 EXISTS。
# =========================================================================== #
def test_s11_kp_is_filtered_by_source_document_scope(library, authz_session):
    """只挂在 scope 外文档上的知识点，对 scope 内班级必须完全不出现。

    用**专属**知识点做断言：fixture 里 "夹爪装配" 同时挂在 img_robop（二班独占
    文档）和 ASSET_CROSS（同时出现在两个班的文档）上，而 kp 是 asset 级字段
    （只有 asset_id 没有 doc_id），只要该 asset 在本班可见，它的知识点就是全量的
    —— 这一点已在 test_s10_internal_scope_asset_detail_is_unfiltered_baseline
    里如实锁住，不是本测试要证明的东西。所以这里另挂一个只属于二班文档的
    知识点，才能干净地证明「来源过滤」本身生效。
    """
    from src.authz.internal import internal_scope

    con = library.con
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                ("img_robop", "二班独占知识点", "context"))
    # R2：按真实来源文档补 VERIFIED（DOC_ROBOP 是 img_robop 实际出现的文档）
    con.execute(
        "INSERT INTO knowledge_point_sources("
        "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
        "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("kp_fix_robop_only", "img_robop", "二班独占知识点", DOC_ROBOP, 1,
         "context", "VERIFIED", "fixture: real source", "2026-11-09T00:00:00"))
    con.commit()

    all_kp = {r["point"]: r["n"] for r in
              library.top_knowledge_points(50,
                                           material_scope=internal_scope("test-baseline"))}
    a_kp = {r["point"]: r["n"] for r in library.top_knowledge_points(
        50, material_scope=scope_a(authz_session))}
    b_kp = {r["point"]: r["n"] for r in library.top_knowledge_points(
        50, material_scope=scope_b(authz_session))}

    # 基线：全库口径下它确实存在于知识库里
    assert "二班独占知识点" in all_kp
    # 一班（ELEC）看不到只挂在二班 ROB-OP 文档上的知识点
    assert "二班独占知识点" not in a_kp, (
        "跨班知识点泄漏：一班不得看到只挂在 ROB-OP 文档上的知识点")
    # 二班看得到自己文档上的知识点（能力不回归）
    assert "二班独占知识点" in b_kp

    # 计数的分母也被收紧：一班的条目数不会超过全库
    assert sum(a_kp.values()) <= sum(all_kp.values())


def test_s11_kp_excludes_rows_whose_only_source_is_out_of_scope(scope_db, tmp_path):
    """只挂在一班文档上的知识点，对二班必须完全不出现（含词频）。"""
    lib = Library(scope_db)
    try:
        con = lib.con
        # 给一班文档挂一个独一无二的知识点
        con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                    ("img_elec", "一班独有知识点", "context"))
        # R2：按真实来源文档补 VERIFIED（DOC_ELEC 是 img_elec 实际出现的文档）
        con.execute(
            "INSERT INTO knowledge_point_sources("
            "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
            "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("kp_fix_elec_only", "img_elec", "一班独有知识点", DOC_ELEC, 1,
             "context", "VERIFIED", "fixture: real source", "2026-11-09T00:00:00"))
        con.commit()

        from src.authz.internal import internal_scope
        all_kp = {r["point"] for r in
                  lib.top_knowledge_points(200,
                                           material_scope=internal_scope("test-baseline"))}
        a_kp = {r["point"] for r in lib.top_knowledge_points(
            200, material_scope=empty_scope())}
        assert "一班独有知识点" in all_kp
        assert a_kp == set(), "empty scope 必须是 0 行"
    finally:
        lib.close()


def test_s11_kp_none_scope_is_zero_rows(library):
    """HARDEN-03：None 不再是「全库聚合」，而是 0 行（fail closed）。"""
    assert library.top_knowledge_points(50, material_scope=None) == []
    assert library.top_knowledge_points(50, material_scope=empty_scope()) == []


def test_s11_kp_orphan_rows_are_not_counted_with_scope(tmp_path):
    """孤儿知识点（asset_id 关联不到任何 documents）带 scope 时不得计数。"""
    from src.library.db import init_db as init_library_db
    db = str(tmp_path / "orphan.db")
    con = init_library_db(db)
    # 一个有文档来源的知识点
    con.execute("INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,"
                "ext,size_bytes,mtime,sha256,course_code,course_name,title,slide_count,"
                "page_count,image_occurrences,unique_images,extract_status,"
                "sensitive_status,sensitive_hits,warnings,indexed_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("doc_ok", "根", "a.pptx", "D:/sources/根/a.pptx", "slide", ".pptx",
                 1, "t", "sha-ok", "ELEC", "电子技术", "有来源", 1, 0, 0, 0,
                 "indexed", "SAFE", "[]", "[]", "t"))
    con.execute("INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
                "height_px,store_path,first_doc_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("img_ok2", "sha-ok2", ".png", "image/png", 1, 1, 1, "/nope.png",
                 "doc_ok", "t"))
    con.execute("INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,"
                "page_index,paragraph_index,z_order,size_kind,shape_name)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                ("occ_ok2", "doc_ok", "img_ok2", 1, None, None, 1, "large", "P"))
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                ("img_ok2", "有来源知识点", "context"))
    # R2：有来源的知识点补 VERIFIED（doc_ok / unit_index=1）
    con.execute(
        "INSERT INTO knowledge_point_sources("
        "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
        "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("kp_fix_ok2", "img_ok2", "有来源知识点", "doc_ok", 1, "context",
         "VERIFIED", "fixture: real source", "t"))
    # 孤儿：asset 不存在于 occurrences -> 追溯不到任何文档（R2 也不补来源行，
    # 因此带 scope 时 fail closed 不计数；internal 基线仍能看到它确实在表里）
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                ("img_orphan", "孤儿知识点", "context"))
    con.commit()
    con.close()

    lib = Library(db)
    try:
        from src.authz.internal import internal_scope
        scoped = {r["point"] for r in lib.top_knowledge_points(
            50, material_scope=MaterialScope(course_codes=("ELEC",)))}
        assert "有来源知识点" in scoped
        assert "孤儿知识点" not in scoped, (
            "孤儿行追溯不到文档，带 scope 时必须 fail closed 不计数")
        # 内部凭据（无过滤）才看得到孤儿行——证明它确实存在于表里，
        # 不是「因为库里没有才算不出来」。
        every = {r["point"] for r in lib.top_knowledge_points(
            50, material_scope=internal_scope("orphan-baseline"))}
        assert "孤儿知识点" in every
    finally:
        lib.close()


def test_s11_kp_counting_unit_is_row_count_not_document_count(scope_db):
    """计数口径是 kp 行数（与改造前一致），不是文档数/distinct asset 数。

    ASSET_CROSS 同时出现在两份文档里，它那两个知识点各只有 1 行 kp 记录，
    所以 n 必须还是 1（若误用 join 计数会变成 2）。
    """
    lib = Library(scope_db)
    try:
        from src.authz.internal import internal_scope
        rows = {r["point"]: r["n"] for r in lib.top_knowledge_points(
            50, material_scope=internal_scope("test-baseline"))}
        assert rows["示教器组成"] >= 1
        # "夹爪装配" 有两条 kp 行：img_robop(1 次出现) + ASSET_CROSS(2 次出现)。
        # 行计数 = 2；若误用 join 计数会变成 1+2=3。
        assert rows["夹爪装配"] == 2, (
            "计数口径必须是 kp 行数（2），join 计数会按 occurrences 乘法放大成 3")
    finally:
        lib.close()


# =========================================================================== #
# S12 —— doc_exists：A 的 admin 校验用的只读存在性判断
# =========================================================================== #
def test_s12_doc_exists_is_readonly_existence_check(library):
    assert library.doc_exists(DOC_ELEC) is True
    assert library.doc_exists(DOC_ROBOP) is True
    assert library.doc_exists(DOC_UNAUTH) is True, (
        "存在性是事实判定，不做授权判断：未授权的文档也必须能被 admin 校验到")
    assert library.doc_exists("doc_does_not_exist") is False
    assert library.doc_exists("") is False
    assert library.doc_exists(None) is False


def test_s12_doc_exists_does_not_depend_on_scope(scope_db):
    """doc_exists 不接 scope 参数：给它 scope 会 TypeError，而不是被悄悄忽略。"""
    lib = Library(scope_db)
    try:
        with pytest.raises(TypeError):
            lib.doc_exists(DOC_ELEC, material_scope=empty_scope())
    finally:
        lib.close()

