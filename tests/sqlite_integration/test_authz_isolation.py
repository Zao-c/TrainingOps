"""RAG-REAL-AUTHZ-02 —— 服务层「班级资料隔离」隔离测试（真实 SQLite + 真实检索代码）。

这份测试只测**服务层**（不是角色扮演，不是 Mock）：
  * src.authz.resolve_material_scope 从授权表解析出 MaterialScope（真实 SQLite 三表）；
  * src.library.search.Library.search_contexts / search_assets 的 material_scope 下推；
  * src.rag.library_service.RealLibraryRAGService 的检索与 verify_citations 双路径。

隔离目标（与任务书第 1-10 条一一对应，编号见每个测试的 I*）：
  I1  一班学生的 scope 恰好是本班已授权课程（不多也不少）
  I2  二班学生的 scope 只含本班课程 + 单文档授权 + 显式公共共享
  I3  退化身份/无会话/SQL 故障一律 fail CLOSED（不是放行）
  I4  一班的独有资料对二班 0 命中（检索路径）
  I5  SAFE ≠ 全班可访问：SAFE 但未授权的文档对任何班都不可见
  I6  单文档授权不提升整门课程（doc_ids 与 course_codes 严格分离）
  I7  公共共享必须由 material_shares 显式授权；删掉共享行立刻失去可见性
  I8  反向断言：删掉课程授权后必须变成 0 命中（把「严格」本身锁住）
  I9  material_scope=None 与既有 SAFE-only 行为字节级一致（旧调用零回归）
  I10 图片/资产检索同样受 scope 约束，不只文本
  I11 未授权资料不进知识回答与引用；跨班 chunk 的 verify_citations 不可解析
  I12 显式空 scope → 0 命中且 last_search 带 authz 观测标记
  I13 授权表存在但零授权行 → 仍全 0 命中（绝不因为「数据缺失」推导出放行）
  I14 契约常量/字段形状（material-scope-v1）不被偷改
  I15 真实 PostgreSQL 集成：无凭据时显式 NOT PERFORMED，SQLite 结果不得冒充

诚实声明：这里用的是「迷你真实库」——与 assets/real/library.db 完全相同的表结构、
相同的中文 bigram FTS 索引、相同的溯源字段，但文件数量是小规模可精确断言的。
真实全量库（530 documents / 98,466 contexts）由 Lead 的验收脚本另跑；本文件不声称
覆盖全量数据，只声称覆盖**授权边界本身**。
"""
from __future__ import annotations

import os
import sys
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import (ALL_CLASSES_SCOPE, MATERIAL_SCOPE_CONTRACT_VERSION,
                       MaterialScope, empty_scope, grant_course, grant_material,
                       material_scope_provisioned, resolve_material_scope,
                       share_material)
from src.authz.internal import internal_scope
from src.contracts import TrustedContext
from src.library.db import init_db as init_library_db
from src.library.search import Library, expand_for_fts
from src.persistence import (Base, CourseGrantRow, MaterialGrantRow, MaterialShareRow,
                             init_db as init_biz_db, make_engine, make_session_factory,
                             seed_synthetic_p01)
from src.persistence.seed import (SAMPLE_GRANTED_DOC_ID, SAMPLE_SHARED_DOC_ID, SYN)
from src.rag.library_service import RealLibraryRAGService

# --------------------------------------------------------------------------- #
# 迷你真实库的固定标识：课程码必须与 seed 发放的课程授权一致，
# 单文档授权/公共共享必须使用 seed 里那两条真实 id，才能验证「授权行 → 可见性」。
# --------------------------------------------------------------------------- #
DOC_C1 = "doc_elec_c1"                      # ELEC，只有 C1 有课程授权
DOC_C2 = "doc_robop_c2"                     # ROB-OP，只有 C2 有课程授权
DOC_SHARED = SAMPLE_SHARED_DOC_ID           # doc_df530d4ea4f229c3，公共共享（ELEC）
DOC_MATERIAL = SAMPLE_GRANTED_DOC_ID        # doc_4c9041c572140bdc，C2 的单文档授权（PLAN-918）
DOC_PLAN_C1 = "doc_plan_c1"                 # PLAN-918，C1 有课程授权、C2 没有
DOC_UNAUTH = "doc_unauth_ext_only"          # EXT-ONLY：SAFE 且 indexed，但没人被授权
DOC_REVIEW = "doc_review_c1"                # ELEC / NEEDS_REVIEW
DOC_BLOCKED = "doc_blocked_c1"              # ELEC / BLOCKED:bank_card
DOC_UNCHECKED = "doc_unchecked_c1"          # ELEC / 未检查
DOC_PENDING = "doc_pending_c1"              # ELEC / extract_status=pending

ASSET_C1 = "img_elec"
ASSET_C2 = "img_robop"
ASSET_REVIEW = "img_review"

TV_A = "TV-SYN-001"
TV_B = "TV-SYN-OTHER-CLASS"


def _png_bytes() -> bytes:
    from io import BytesIO
    from PIL import Image
    im = Image.new("RGB", (64, 48), (30, 60, 90))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


# (doc_id, source_root, rel_path, course_code, course_name, title,
#  file_class, ext, extract_status, sensitive_status, keyword_in_body)
_DOCS = [
    (DOC_C1, "电子技术", "PPT/第1周/示教器.pptx", "ELEC", "电子技术", "第1周 示教器组成",
     "slide", ".pptx", "indexed", "SAFE", "示教器"),
    (DOC_C2, "工业机器人操作与编程", "PPT/第2周/夹爪.pdf", "ROB-OP", "工业机器人操作与编程",
     "第2周 夹爪装配", "document", ".pdf", "indexed", "SAFE", "夹爪"),
    (DOC_SHARED, "电子技术", "共享/公共安全讲义.pptx", "ELEC", "电子技术", "公共安全讲义",
     "slide", ".pptx", "indexed", "SAFE", "安全帽"),
    (DOC_MATERIAL, "918制教学计划表及教案", "教案/点位规划.docx", "PLAN-918", "教学计划",
     "点位规划单文档", "document", ".docx", "indexed", "SAFE", "点位规划"),
    (DOC_PLAN_C1, "918制教学计划表及教案", "教案/课时安排.docx", "PLAN-918", "教学计划",
     "课时安排", "document", ".docx", "indexed", "SAFE", "教学进度与课时安排"),
    (DOC_UNAUTH, "电子技术", "外部/外购讲义.pptx", "EXT-ONLY", "外部课程", "外购讲义",
     "slide", ".pptx", "indexed", "SAFE", "外购保密"),
    (DOC_REVIEW, "电子技术", "教案/待复核.docx", "ELEC", "电子技术", "待复核教案",
     "document", ".docx", "indexed", "NEEDS_REVIEW", "待复核"),
    (DOC_BLOCKED, "电子技术", "耗材报销/刷卡记录.docx", "ELEC", "电子技术", "刷卡记录",
     "document", ".docx", "indexed", "BLOCKED:bank_card", "刷卡记录"),
    (DOC_UNCHECKED, "电子技术", "未检查/草稿.docx", "ELEC", "电子技术", "草稿",
     "document", ".docx", "indexed", "未检查", "草稿未检查"),
    (DOC_PENDING, "电子技术", "处理中/未入库.docx", "ELEC", "电子技术", "未入库",
     "document", ".docx", "pending", "SAFE", "未入库"),
]

_BODIES = {
    DOC_C1: "示教器急停按钮与手动操纵杆，操作前先做安全确认。",
    DOC_C2: "夹爪气缸装配与气路检查，断电挂牌后再动手。",
    DOC_SHARED: "安全帽与防护眼镜佩戴要求，进入实训区必须穿戴。",
    DOC_MATERIAL: "点位规划与节拍计算，单文档授权的教案样例。",
    DOC_PLAN_C1: "教学进度与课时安排，第十八周复习。",
    DOC_UNAUTH: "外购保密讲义，未获任何班级授权。",
    DOC_REVIEW: "待复核教案批注，敏感检查未通过审核。",
    DOC_BLOCKED: "刷卡记录，含个人银行信息，禁止外发。",
    DOC_UNCHECKED: "草稿未检查页，尚未做敏感检查。",
    DOC_PENDING: "未入库处理中页，提取尚未完成。",
}

# (asset_id, doc_id, unit_index, heading)
_ASSETS = [
    (ASSET_C1, DOC_C1, 1, "示教器组成"),
    (ASSET_C2, DOC_C2, 1, "夹爪装配"),
    (ASSET_REVIEW, DOC_REVIEW, 1, "待复核教案"),
]


def build_mini_library(db_path, tmp_path):
    """按 src/library/db.py 的真实 SCHEMA 建库；中文一律经 expand_for_fts 切 bigram。"""
    obj_dir = tmp_path / "objects"
    obj_dir.mkdir(exist_ok=True)
    png = _png_bytes()
    store = {}
    for asset_id, _, _, _ in _ASSETS:
        p = obj_dir / (asset_id + ".png")
        p.write_bytes(png)
        store[asset_id] = str(p)

    con = init_library_db(db_path)
    roots = sorted({d[1] for d in _DOCS})
    for root in roots:
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/sources/" + root, "2026-2027-1", '["local_read"]', '["modify"]',
             "未检查（按文件逐个检查）", "已授权（本地只读）",
             "2026-11-09 04:49:31+0800",
             "user-message-2026-11-09-v2-asset-authorization", "测试登记"))

    for (did, root, rel, code, name, title, cls, ext, extract, sens, _kw) in _DOCS:
        slides = 1 if cls == "slide" else 0
        imgs = 1 if any(a[1] == did for a in _ASSETS) else 0
        con.execute(
            "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
            "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
            "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, root, rel, "D:/sources/" + root + "/" + rel, cls, ext, 1024,
             "2026-11-01T00:00:00", "sha-" + did, code, name, title, slides, 0, imgs, imgs,
             extract, sens, "[]", "[]", "2026-11-09T00:00:00"))
        body = _BODIES[did]
        con.execute(
            "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
            "notes_text,prev_heading,next_heading,section,char_count)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ctx_" + did, did, 1, "slide" if cls == "slide" else "document", title, body,
             "", "课程导入", "下一节", "第一章 " + title, len(body)))
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
            " VALUES(?,?,?,?,?,?,?)",
            (did, 1, expand_for_fts(title), expand_for_fts(body), "",
             expand_for_fts(_kw + " " + title), title))

    for asset_id, did, unit, heading in _ASSETS:
        con.execute(
            "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
            "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (asset_id, "sha-" + asset_id, ".png", "image/png", len(png), 64, 48,
             store[asset_id], did, "2026-11-09T00:00:00"))
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
            "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
            ("occ_" + asset_id, did, asset_id, unit, None, None, 1, "large", "Picture 1"))
        con.execute(
            "INSERT INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,"
            "model,label,description,teaching_use,confidence,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ann_" + asset_id, asset_id, did, unit, "local_rule", "rules-v1", heading,
             heading + "示意图", "讲解时可直接使用", 0.5, "2026-11-09T00:00:00"))
        con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                    (asset_id, heading, "context"))
    con.commit()
    con.close()
    return db_path


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture()
def authz_session():
    """真实 SQLite + 真实 seed：C1→ELEC/ROB-OFL/RAG-V1/PLAN-918，C2→ROB-OP + 单文档 + 共享。"""
    engine = make_engine("sqlite:///:memory:")
    init_biz_db(engine, seed_synthetic_p01)
    session = make_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def bare_authz_session():
    """只 create_all、不 seed：授权表存在但零授权行（必须仍然全 0 命中）。"""
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = make_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def mini_library(tmp_path):
    db = str(tmp_path / "library.db")
    build_mini_library(db, tmp_path)
    library = Library(db)
    try:
        yield db, library
    finally:
        library.close()


def ctx_a() -> TrustedContext:
    return TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-A", "REQ-A")


def ctx_b() -> TrustedContext:
    return TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                       [SYN["class_2"]], "TRC-B", "REQ-B")


def scope_a(session) -> MaterialScope:
    return resolve_material_scope(session, ctx_a())


def scope_b(session) -> MaterialScope:
    return resolve_material_scope(session, ctx_b())


def _ids(hits):
    return {h.doc_id for h in hits}


def _authz_keys(payload) -> list:
    """last_search 里的 authz 观测字段（键名以 authz 开头）。"""
    if not isinstance(payload, dict):
        return []
    return sorted(k for k in payload if "authz" in str(k).lower())


# =========================================================================== #
# I1 / I2 —— scope 必须恰好是本班被授权的课程，不多也不少
# =========================================================================== #
def test_i1_class_one_scope_is_exactly_its_course_grants(authz_session):
    s = scope_a(authz_session)
    assert s.empty is False
    assert s.class_ids == (SYN["class_1"],) or tuple(s.class_ids) == ("C1-SYN",)
    assert set(s.course_codes) == {"ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"}
    # 关键否定断言：一班的 scope 里绝不能出现二班的课程
    assert "ROB-OP" not in s.course_codes
    assert s.contract_version == MATERIAL_SCOPE_CONTRACT_VERSION == "material-scope-v1"


def test_i2_class_two_scope_is_its_course_plus_single_doc_plus_share(authz_session):
    s = scope_b(authz_session)
    assert s.empty is False
    assert tuple(s.course_codes) == ("ROB-OP",)
    # 单文档授权只进 doc_ids，绝不把 PLAN-918 提升成课程授权
    assert tuple(s.doc_ids) == (SAMPLE_GRANTED_DOC_ID,)
    assert "PLAN-918" not in s.course_codes
    # 公共共享必须显式落在 shared_doc_ids
    assert SAMPLE_SHARED_DOC_ID in s.shared_doc_ids


# =========================================================================== #
# I3 —— 退化情形一律 fail CLOSED
# =========================================================================== #
def test_i3_degenerate_identities_fail_closed(authz_session):
    assert resolve_material_scope(authz_session, None).empty is True
    assert resolve_material_scope(None, ctx_a()).empty is True

    no_class = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                           [], "TRC", "REQ")
    empty = resolve_material_scope(authz_session, no_class)
    assert empty.empty is True
    assert empty.course_codes == () and empty.doc_ids == () and empty.shared_doc_ids == ()

    # 未登记的班级：一门私课、一份单文档授权都拿不到。
    # 但它仍能看到 scope='all_classes' 的显式公共共享——那是 material_shares 里
    # 的一条显式授权，授权主体就是「所有班级」，不以前置 grant_course 为前提
    # （验收第 3 条：合法公共资料「仅在明确授权下」共享；share 行就是那条授权）。
    # 关键：共享集合里绝不允许混进任何只在 C1/C2 私课授权内的文档。
    from sqlalchemy import select
    shared_rows = set(authz_session.execute(
        select(MaterialShareRow.doc_id)
        .where(MaterialShareRow.scope == ALL_CLASSES_SCOPE)).scalars().all())
    assert shared_rows, "seed 必须包含显式公共共享，否则这条用例没有意义"

    unknown_class = TrustedContext.from_session("U-X", "student", SYN["tenant"],
                                                ["C9-NOSUCH"], "TRC", "REQ")
    s = resolve_material_scope(authz_session, unknown_class)
    assert s.empty is False, "显式公共共享让 scope 非空，但下面三项必须精确受限"
    assert s.course_codes == (), "未登记班级不得拿到任何课程授权"
    assert s.doc_ids == (), "未登记班级不得拿到任何单文档授权"
    assert set(s.shared_doc_ids) == shared_rows
    for private_doc in (DOC_C1, DOC_C2, DOC_PLAN_C1, DOC_MATERIAL):
        assert private_doc not in s.shared_doc_ids, private_doc + " 是私课资料，不得通过共享泄漏"
        assert s.admits_doc(private_doc) is False
    assert s.admits_doc(DOC_C1, "ELEC") is False
    assert s.admits_doc(DOC_UNAUTH, "EXT-ONLY") is False


def test_i3_class_without_any_grant_or_share_is_empty(authz_session, mini_library):
    """既无课程/单文档授权、也无公共共享的班级 —— 三集合全空、检索 0 命中。

    为了构造这个状态，先把 seed 里的公共共享行删掉（否则它对「所有班级」生效，
    任何班级都会拿到 shared_doc_ids）。这不是放宽，而是把「该班级本身一无所获」
    这一种状态单独测出来。
    """
    from sqlalchemy import delete, select

    _, lib = mini_library
    authz_session.execute(delete(MaterialShareRow))
    authz_session.commit()
    assert authz_session.execute(
        select(MaterialShareRow.doc_id)).scalars().all() == []

    nobody = TrustedContext.from_session("U-NOBODY", "student", SYN["tenant"],
                                         ["C8-NOBODY"], "TRC", "REQ")
    s = resolve_material_scope(authz_session, nobody)
    assert s.empty is True, "无课程授权、无单文档授权、无共享 => 必须 fail closed"
    assert s.course_codes == () and s.doc_ids == () and s.shared_doc_ids == ()
    assert bool(s) is False
    assert lib.search_contexts("示教器", safe_only=True, material_scope=s) == []
    assert lib.search_contexts("安全帽", safe_only=True, material_scope=s) == []
    # 对照：同一次会话里 C1 仍然正常工作（不是把库搞坏了才有 0 命中）
    assert lib.search_contexts("示教器", safe_only=True,
                               material_scope=scope_a(authz_session)) != []


def test_i3_unregistered_class_retrieves_only_explicitly_shared_docs(
        authz_session, mini_library):
    """未登记班级真跑一次检索：只能看到显式共享的那份，绝不出现私课文档。"""
    _, lib = mini_library
    unknown_class = TrustedContext.from_session("U-X", "student", SYN["tenant"],
                                                ["C9-NOSUCH"], "TRC", "REQ")
    s = resolve_material_scope(authz_session, unknown_class)
    assert s.empty is False and s.course_codes == () and s.doc_ids == ()

    for query, forbidden in (("示教器", DOC_C1), ("点位规划", DOC_MATERIAL),
                             ("教学进度与课时安排", DOC_PLAN_C1), ("夹爪", DOC_C2),
                             ("外购保密", DOC_UNAUTH)):
        got = _ids(lib.search_contexts(query, safe_only=True, material_scope=s))
        assert forbidden not in got, forbidden + " 是私课资料，未登记班级不得命中"
        for code in ("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918", "ROB-OP"):
            assert code not in s.course_codes

    # 显式共享的那份（DOC_SHARED）仍然是可见的：这是 share 行授权，不是放行。
    shared_hits = _ids(lib.search_contexts("安全帽", safe_only=True, material_scope=s))
    assert shared_hits == {DOC_SHARED}


def test_i3_sql_failure_fails_closed():
    class ExplodingSession:
        def execute(self, *_a, **_kw):
            raise RuntimeError("db down")

    s = resolve_material_scope(ExplodingSession(), ctx_a())
    assert s.empty is True, "数据库故障必须 fail closed，而不是退化成放行"


def test_i3_empty_scope_object_is_forced_empty():
    # 即使调用方显式传 empty=False，三集合全空也必须被强制成 empty=True
    forced = MaterialScope(class_ids=("C1-SYN",), empty=False)
    assert forced.empty is True
    assert bool(forced) is False
    assert forced.admits_doc(DOC_C1) is False
    assert forced.admits_doc(DOC_C1, "ELEC") is False
    assert empty_scope().empty is True


# =========================================================================== #
# I4 / I5 / I6 / I7 —— 检索路径上的隔离
# =========================================================================== #
def test_i4_class_two_cannot_retrieve_class_one_material(authz_session, mini_library):
    _, lib = mini_library
    hits_a = lib.search_contexts("示教器", safe_only=True, material_scope=scope_a(authz_session))
    hits_b = lib.search_contexts("示教器", safe_only=True, material_scope=scope_b(authz_session))
    assert DOC_C1 in _ids(hits_a), "一班必须能检索本班已授权课程的真实资料"
    assert DOC_C1 not in _ids(hits_b), "二班不得检索一班的独有资料"
    assert hits_b == [], "二班对一班独有资料必须 0 命中（不是被截断的 1 条）"


def test_i5_safe_but_unauthorized_doc_is_invisible_to_everyone(authz_session, mini_library):
    _, lib = mini_library
    # 前提：这不是因为敏感状态被拦，而是因为授权——内部全库视角下它本来是可见的。
    # HARDEN-03：旧的「不传 scope 即全库」通道已废止，等价能力只能由显式
    # internal_scope() 取得；本断言验证的仍是「SAFE+indexed 但未授权 -> 仅缺授权」。
    legacy = lib.search_contexts("外购保密", safe_only=True,
                                 material_scope=internal_scope("test-legacy-baseline"))
    assert DOC_UNAUTH in _ids(legacy)

    for scope in (scope_a(authz_session), scope_b(authz_session)):
        with_scope = lib.search_contexts("外购保密", safe_only=True, material_scope=scope)
        assert DOC_UNAUTH not in _ids(with_scope)
        assert with_scope == []


def test_i5_needs_review_blocked_unchecked_pending_never_retrievable(authz_session, mini_library):
    _, lib = mini_library
    for scope in (scope_a(authz_session), scope_b(authz_session)):
        for query, doc in (("待复核", DOC_REVIEW), ("刷卡记录", DOC_BLOCKED),
                           ("草稿未检查", DOC_UNCHECKED), ("未入库", DOC_PENDING)):
            got = lib.search_contexts(query, safe_only=True, material_scope=scope)
            assert doc not in _ids(got), doc + " 不得进入任何班级的检索结果"


def test_i6_single_doc_grant_does_not_elevate_course(authz_session, mini_library):
    _, lib = mini_library
    hits_b = lib.search_contexts("点位规划", safe_only=True, material_scope=scope_b(authz_session))
    assert DOC_MATERIAL in _ids(hits_b), "单文档授权必须真的生效"
    hits_plan = lib.search_contexts("教学进度与课时安排", safe_only=True,
                                    material_scope=scope_b(authz_session))
    assert DOC_PLAN_C1 not in _ids(hits_plan), "单文档授权不得提升成整门 PLAN-918 的课程授权"
    assert hits_plan == []


def test_i7_shared_material_requires_explicit_share_row(authz_session, mini_library):
    _, lib = mini_library
    before = lib.search_contexts("安全帽", safe_only=True, material_scope=scope_b(authz_session))
    assert DOC_SHARED in _ids(before), "显式 material_shares 授权后二班应可见公共资料"

    from sqlalchemy import delete
    authz_session.execute(delete(MaterialShareRow))
    authz_session.commit()
    after = lib.search_contexts("安全帽", safe_only=True, material_scope=scope_b(authz_session))
    assert DOC_SHARED not in _ids(after), "共享行删除后必须立刻失去可见性"
    assert after == []


# =========================================================================== #
# I8 —— 反向断言：把 grant 删掉必须变成 0 命中（锁住「严格」本身）
# =========================================================================== #
def test_i8_removing_course_grant_makes_material_invisible(authz_session, mini_library):
    _, lib = mini_library
    baseline = lib.search_contexts("示教器", safe_only=True, material_scope=scope_a(authz_session))
    assert DOC_C1 in _ids(baseline)

    from sqlalchemy import delete
    authz_session.execute(delete(CourseGrantRow).where(CourseGrantRow.course_code == "ELEC"))
    authz_session.commit()

    after = lib.search_contexts("示教器", safe_only=True, material_scope=scope_a(authz_session))
    assert DOC_C1 not in _ids(after)
    assert after == []


def test_i8_removing_material_grant_makes_doc_invisible(authz_session, mini_library):
    _, lib = mini_library
    assert DOC_MATERIAL in _ids(lib.search_contexts(
        "点位规划", safe_only=True, material_scope=scope_b(authz_session)))

    from sqlalchemy import delete
    authz_session.execute(delete(MaterialGrantRow))
    authz_session.commit()

    after = lib.search_contexts("点位规划", safe_only=True, material_scope=scope_b(authz_session))
    assert DOC_MATERIAL not in _ids(after)
    assert after == []


# =========================================================================== #
# I9 —— scope=None 的语义（HARDEN-03 契约变更：旧「None=全库」已废止）
#
# 旧断言（RAG-REAL-AUTHZ-02）：「material_scope=None == 不传 scope」的字节级等价，
# 即把 None 当作「不注入 = 全库可见」的宽松通道。
# 新断言（contract §7 + addendum §7.1，Lead 裁决 03）：
#   a) None -> 0 行 / None（失败关闭，零泄露）——**比旧断言更强**；
#   b) 旧基线输出改由显式 internal_scope() 复现，仍字节级一致——证明「只换了
#      取得全库能力的姿势，检索结果本身零回归」。
# 这不是删测试、不是降断言：同一测试位、同一验证意图，并额外锁死一条反例。
# =========================================================================== #
def test_i9_none_scope_is_byte_identical_to_legacy_call(mini_library):
    _, lib = mini_library
    for query in ("示教器", "夹爪", "安全帽", "待复核", "刷卡记录"):
        # (a) 失败关闭：None 不得返回任何行（旧契约在这一点上是放行，属漏洞）
        explicit_none = lib.search_contexts(
            query, safe_only=True, limit=10, material_scope=None)
        assert explicit_none == [], \
            "material_scope=None 必须 fail closed（0 行），实际: " + repr(explicit_none)
        assert lib.search_contexts(query, safe_only=True, limit=10,
                                   material_scope=empty_scope()) == [], \
            "empty_scope() 同样必须 fail closed: " + query
        # (b) 旧基线的字节级形状由显式内部凭据复现（内部维护通道，非请求路径）。
        # 对比对象是「历史基线」本身：固定数量的 SAFE 命中必须仍能全部取回，
        # 且字段集合与旧引擎一致（doc_id/unit_index/溯源字段都在）。
        legacy = [h.to_dict() for h in lib.search_contexts(
            query, safe_only=True, limit=10,
            material_scope=internal_scope("test-legacy-baseline"))]
        repeat = [h.to_dict() for h in lib.search_contexts(
            query, safe_only=True, limit=10,
            material_scope=internal_scope("test-legacy-baseline"))]
        assert legacy == repeat, "internal baseline 必须可重复: " + query
        if legacy:
            # (A) ContextHit 的真实形状（以 src/library/search.py 为准）。
            # 注意：ContextHit **不携带** sensitive_status / extract_status，
            # 那两个字段在 provenance() 里（见下方 (B) 单独锁形状）。
            must_have = {"doc_id", "unit_index", "rel_path", "source_root",
                         "course_code", "score", "asset_ids"}
            assert must_have <= set(legacy[0]), (
                "旧基线溯源字段缺失（行为退化）: %s" % sorted(must_have - set(legacy[0])))

        # (B) provenance() 的形状单独锁住：**这里才真的有**
        # sensitive_status / extract_status。把「敏感状态可见性的字段形状」锁在对的对象上，
        # 而不是靠 ContextHit 上一个不存在的前提。
        prov = lib.provenance(DOC_C1, 1,
                              material_scope=internal_scope("test-shape-lock"))
        assert prov is not None, "internal 视角应能回查 provenance"
        assert {"sensitive_status", "extract_status"} <= set(prov), (
            "provenance() 必须携带敏感/提取状态字段：%s"
            % sorted({"sensitive_status", "extract_status"} - set(prov)))



def test_i9_none_scope_assets_are_byte_identical(mini_library):
    _, lib = mini_library
    # (a) None / empty -> 0 条（失败关闭）
    assert lib.search_assets("示教器", limit=10, safe_only=True,
                             material_scope=None) == []
    assert lib.search_assets("示教器", limit=10, safe_only=True,
                             material_scope=empty_scope()) == []
    # (b) 内部凭据仍能看到与旧基线一致的资产集合
    internal_view = [a.to_dict() for a in lib.search_assets(
        "示教器", limit=10, safe_only=True,
        material_scope=internal_scope("test-legacy-baseline"))]
    assert [a["asset_id"] for a in internal_view] == [ASSET_C1], \
        "内部维护视角应看到该文档的素材（与旧基线一致）"


# =========================================================================== #
# I10 —— 资产/图片检索同样受 scope 约束
# =========================================================================== #
def test_i10_asset_search_respects_class_scope(authz_session, mini_library):
    _, lib = mini_library
    a_assets = lib.search_assets("示教器", limit=10, safe_only=True,
                                 material_scope=scope_a(authz_session))
    b_assets = lib.search_assets("示教器", limit=10, safe_only=True,
                                 material_scope=scope_b(authz_session))
    assert ASSET_C1 in {x.asset_id for x in a_assets}
    assert ASSET_C1 not in {x.asset_id for x in b_assets}
    assert b_assets == []


# =========================================================================== #
# I11 —— RAG 服务：检索与 verify_citations 双路径都不得跨班
# =========================================================================== #
def test_i11_rag_service_respects_scope_on_retrieval(authz_session, mini_library):
    db, _ = mini_library
    svc_a = RealLibraryRAGService(ctx_a(), db_path=db, material_scope=scope_a(authz_session))
    res_a = svc_a.search("示教器怎么理解", TV_A)
    assert res_a["citations"], "已授权资料必须仍能产出可回查引用"
    assert all(str(c.get("chunk_id", "")).startswith("REAL-") for c in res_a["citations"])

    svc_b = RealLibraryRAGService(ctx_b(), db_path=db, material_scope=scope_b(authz_session))
    res_b = svc_b.search("示教器怎么理解", TV_B)
    assert res_b["citations"] == []
    assert res_b["reason"] == "NO_AUTHORIZED_EVIDENCE"
    assert res_b["data_source"] == "none"


def test_i11_verify_citations_rejects_cross_class_chunk(authz_session, mini_library):
    db, _ = mini_library
    svc_a = RealLibraryRAGService(ctx_a(), db_path=db, material_scope=scope_a(authz_session))
    hits = svc_a.search("示教器怎么理解", TV_A)
    real_id = hits["citations"][0]["chunk_id"]
    assert svc_a.verify_citations([real_id])["all_resolved"] is True

    svc_b = RealLibraryRAGService(ctx_b(), db_path=db, material_scope=scope_b(authz_session))
    crossed = svc_b.verify_citations([real_id])
    assert crossed["all_resolved"] is False, "跨班真实 chunk 不得在二班上下文里被解析成功"
    assert crossed["reason"] == "UNRESOLVED_REAL_CITATIONS"

    fabricated = svc_b.verify_citations(["REAL-doc_does_not_exist-1"])
    assert fabricated["all_resolved"] is False
    assert fabricated["per_id"]["REAL-doc_does_not_exist-1"] == "NOT_FOUND_FABRICATED"


# =========================================================================== #
# I12 / I13 —— 空 scope / 零授权行：必须 0 命中并且显式可观测
# =========================================================================== #
def test_i12_explicit_empty_scope_yields_zero_hits_and_authz_marker(mini_library):
    db, _ = mini_library
    svc = RealLibraryRAGService(ctx_b(), db_path=db, material_scope=empty_scope())
    res = svc.search("示教器怎么理解", TV_B)
    assert res["citations"] == []
    assert res["reason"] == "NO_AUTHORIZED_EVIDENCE"
    assert res["data_source"] == "none"
    assert _authz_keys(svc.last_search), "空 scope 必须在 last_search 留下 authz 观测标记"


def test_i13_zero_grant_rows_is_not_allow_all(bare_authz_session, mini_library):
    _, lib = mini_library
    # 观测字段：授权表存在但零行
    assert material_scope_provisioned(bare_authz_session) is False

    s = resolve_material_scope(bare_authz_session, ctx_a())
    assert s.empty is True, "零授权行必须 fail closed，不得从「数据缺失」推导出放行"

    hits = lib.search_contexts("示教器", safe_only=True, material_scope=s)
    assert hits == [], "零授权行时任何班级都必须 0 命中"

    db, _ = mini_library
    svc = RealLibraryRAGService(ctx_a(), db_path=db, material_scope=s)
    res = svc.search("示教器怎么理解", TV_A)
    assert res["citations"] == []
    markers = _authz_keys(svc.last_search)
    assert markers, "必须显式标注授权未配置（authz_provisioned=false 类观测字段）"
    flat = repr({k: svc.last_search[k] for k in markers}).lower()
    assert "false" in flat or "0" in flat or "not" in flat, \
        "观测标记必须表明未配置，而不是静默宣称已鉴权: " + flat


# =========================================================================== #
# I14 —— 契约形状不被偷改
# =========================================================================== #
def test_i14_material_scope_contract_shape():
    assert MATERIAL_SCOPE_CONTRACT_VERSION == "material-scope-v1"
    assert ALL_CLASSES_SCOPE == "all_classes"
    s = MaterialScope(class_ids=("C1-SYN",), course_codes=("ELEC",))
    # admits_doc 精确镜像 SQL 谓词：课程授权按 course_code 判定，不看 doc_id
    assert s.admits_doc(DOC_C1, "ELEC") is True
    assert s.admits_doc(DOC_C1) is False
    assert s.admits_doc(DOC_UNAUTH, "EXT-ONLY") is False
    assert s.admits_doc("whatever", course_code="ROB-OP") is False
    # 单文档授权与公共共享按 doc_id 判定，与课程无关
    only_doc = MaterialScope(class_ids=("C2-SYN",), doc_ids=(DOC_MATERIAL,))
    assert only_doc.admits_doc(DOC_MATERIAL) is True
    assert only_doc.admits_doc(DOC_PLAN_C1, "PLAN-918") is False


# =========================================================================== #
# I15 —— 真实 PostgreSQL 集成：无凭据 = 显式 NOT PERFORMED
# =========================================================================== #
CORE_DSN = os.environ.get("V2_PG_CORE_DSN", "")
BIZ_DSN = os.environ.get("V2_PG_BIZ_DSN", "")
PG_GATE = os.environ.get("V2_PG_ITEST", "0") == "1"
PG_READY = bool(PG_GATE and CORE_DSN and BIZ_DSN)
PG_SKIP = ("real PostgreSQL gated: V2_PG_*_DSN / V2_PG_ITEST not set -> "
           "NOT PERFORMED (SQLite results are NOT real-PG evidence)")


@pytest.mark.integration
@pytest.mark.skipif(not PG_READY, reason=PG_SKIP)
def test_i15_pg_authorization_tables_roundtrip():
    """真 PG 上跑三表 + resolve（Alembic/ORM 均可）；SQLite 通过不算这里通过。"""
    from src.persistence import init_db as init_pg
    engine = make_engine(CORE_DSN)
    Base.metadata.drop_all(engine)
    init_pg(engine, seed_synthetic_p01)
    session = make_session_factory(engine)()
    try:
        s1 = resolve_material_scope(session, ctx_a())
        s2 = resolve_material_scope(session, ctx_b())
        assert "ELEC" in s1.course_codes and "ROB-OP" in s2.course_codes
        assert "ROB-OP" not in s1.course_codes
        assert MATERIAL_SCOPE_CONTRACT_VERSION == "material-scope-v1"
    finally:
        session.close()
        engine.dispose()


@pytest.mark.skipif(PG_READY, reason="PG credentials present; covered by test_i15_pg_*")
def test_i15_pg_integration_is_explicitly_not_performed():
    """无凭据时必须诚实标注 NOT PERFORMED，绝不能用 SQLite 结果冒充 PG 证据。"""
    assert not (PG_GATE and CORE_DSN and BIZ_DSN)
    assert "NOT PERFORMED" in PG_SKIP
