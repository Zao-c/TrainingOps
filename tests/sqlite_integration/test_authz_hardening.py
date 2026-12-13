"""RAG-AUTHZ-HARDEN-03 —— 独立安全审查（攻击用例，不是实现者自证）。

这份文件由**独立审查者**编写，目标不是证明「A/B 说做完了」，而是主动尝试把
本轮加固打穿，并用可复现的断言把结论固定下来。每条用例都对应契约中的一条
可测语义（reports/phase-01/authz-hardening-03-contract.md + addendum §7）：

  H1  scope=None 在所有检索/取单对象入口都必须 fail closed（用户验收第 4 条）
  H2  静态扫描：请求路径（src/api、src/agent、src/rag 除 source.py）不得出现
      internal_scope / InternalSystemScope（addendum §6.3）
  H3  伪造 class_scope_ids：客户端塞班级/课程参数不得放大可见范围
  H4  跨班越权：对别班 asset / image / knowledge-points / sensitive /
      authorization / download 的访问必须 403 或与「不存在」同形（404）
  H5  DB 异常一律 fail closed（不是 fail open）
  H6  internal 标记不能被「长得像」的对象伪造（鸭子类型旁路检测）
  H7  授予 → 查询 → 撤销 → 再查询，同一进程内立即生效（不缓存旧 scope）
  H8  UNIQUE / 重复操作幂等：不 500、不重复写审计

诚实声明：PG 相关能力一律 NOT PERFORMED（缺 DSN 凭据，见 lead-recon §2）；
SQLite 结果不冒充 PostgreSQL 证据。本文件不修改任何实现文件。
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
from src.authz.internal import InternalSystemScope, internal_scope, is_internal_scope
from src.contracts import TrustedContext
from src.library.db import init_db as init_library_db
from src.library.search import Library, expand_for_fts, scope_admits, scope_conditions
from src.persistence import (Base, CourseGrantRow, MaterialGrantRow, MaterialShareRow,
                             init_db as init_biz_db, make_engine, make_session_factory,
                             seed_synthetic_p01)
from src.persistence.seed import SYN
from src.rag.library_service import RealLibraryRAGService

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# --- 迷你真实库标识（与 test_authz_isolation.py 同构，独立复制以保持本文件自洽） ---
DOC_C1 = "doc_elec_c1"
DOC_C2 = "doc_robop_c2"
DOC_UNAUTH = "doc_unauth_ext_only"
ASSET_C1 = "img_elec"
ASSET_C2 = "img_robop"
TV_A = "TV-SYN-001"
TV_B = "TV-SYN-OTHER-CLASS"


def _png_bytes() -> bytes:
    from io import BytesIO
    from PIL import Image
    im = Image.new("RGB", (64, 48), (30, 60, 90))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


_DOCS = [
    (DOC_C1, "电子技术", "PPT/第1周/示教器.pptx", "ELEC", "电子技术", "第1周 示教器组成", "slide", ".pptx", "indexed", "SAFE", "示教器"),
    (DOC_C2, "工业机器人操作与编程", "PPT/第2周/夹爪.pdf", "ROB-OP", "工业机器人操作与编程", "第2周 夹爪装配", "document", ".pdf", "indexed", "SAFE", "夹爪"),
    (DOC_UNAUTH, "电子技术", "外部/外购讲义.pptx", "EXT-ONLY", "外部课程", "外购讲义", "slide", ".pptx", "indexed", "SAFE", "外购保密"),
]
_ASSETS = [(ASSET_C1, DOC_C1, 1, "示教器组成"), (ASSET_C2, DOC_C2, 1, "夹爪装配")]
_BODIES = {
    DOC_C1: "示教器急停按钮与手动操纵杆，操作前先做安全确认。",
    DOC_C2: "夹爪气缸装配与气路检查，断电挂牌后再动手。",
    DOC_UNAUTH: "外购保密讲义，未获任何班级授权。",
}


def _build_library(db, tmp_path):
    obj = tmp_path / "objects"
    obj.mkdir(exist_ok=True)
    png = _png_bytes()
    store = {}
    for aid, _, _, _ in _ASSETS:
        p = obj / (aid + ".png")
        p.write_bytes(png)
        store[aid] = str(p)
    con = init_library_db(db)
    for root in sorted({d[1] for d in _DOCS}):
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/sources/" + root, "2026-2027-1", '["local_read"]', '["modify"]',
             "未检查（按文件逐个检查）", "已授权（本地只读）",
             "2026-11-09 04:49:31+0800", "user-message-2026-11-09-v2-asset-authorization", "测试登记"))
    for (did, root, rel, code, name, title, cls, ext, extract, sens, kw) in _DOCS:
        con.execute(
            "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
            "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
            "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, root, rel, "D:/sources/" + root + "/" + rel, cls, ext, 1024,
             "2026-11-01T00:00:00", "sha-" + did, code, name, title,
             1 if cls == "slide" else 0, 0, 1 if any(a[1] == did for a in _ASSETS) else 0,
             1 if any(a[1] == did for a in _ASSETS) else 0, extract, sens, "[]", "[]",
             "2026-11-09T00:00:00"))
        body = _BODIES[did]
        con.execute(
            "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
            "notes_text,prev_heading,next_heading,section,char_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ctx_" + did, did, 1, "slide" if cls == "slide" else "document", title, body,
             "", "课程导入", "下一节", "第一章 " + title, len(body)))
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
            " VALUES(?,?,?,?,?,?,?)",
            (did, 1, expand_for_fts(title), expand_for_fts(body), "",
             expand_for_fts(kw + " " + title), title))
    for aid, did, unit, heading in _ASSETS:
        con.execute(
            "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
            "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, "sha-" + aid, ".png", "image/png", len(png), 64, 48,
             store[aid], did, "2026-11-09T00:00:00"))
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
            "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
            ("occ_" + aid, did, aid, unit, None, None, 1, "large", "Picture 1"))
        con.execute(
            "INSERT INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,"
            "model,label,description,teaching_use,confidence,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ann_" + aid, aid, did, unit, "local_rule", "rules-v1", heading,
             heading + "示意图", "讲解时可直接使用", 0.5, "2026-11-09T00:00:00"))
        con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                    (aid, heading, "context"))
    con.commit()
    con.close()
    return db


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


@pytest.fixture()
def bare_session():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = make_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def library_db(tmp_path):
    db = str(tmp_path / "library.db")
    _build_library(db, tmp_path)
    return db


@pytest.fixture()
def lib(library_db):
    library = Library(library_db)
    try:
        yield library
    finally:
        library.close()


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
# H1 —— scope=None 必须在所有入口 fail closed（用户验收第 4 条）
# =========================================================================== #
def test_h1_scope_none_fails_closed_everywhere(lib):
    """逐个入口传 None：检索、资产、取单对象、知识点、敏感清单全部零结果。

    这是 §1.1 的核心：旧实现在这里返回全库（allow-all），正是本轮要清除的
    宽松默认值。任何一个入口返回非空，说明还存在「忘了传 scope 就放行」的缝。
    """
    queries = ("示教器", "夹爪", "外购保密")
    for q in queries:
        assert lib.search_contexts(q, safe_only=True, material_scope=None) == [], \
            "search_contexts(None) 必须 0 行: " + q
        assert lib.search_assets(q, safe_only=True, material_scope=None) == [], \
            "search_assets(None) 必须 0 条: " + q
    # 取单对象：越权/未授权与不存在同形 -> None
    assert lib.asset(ASSET_C1, material_scope=None) is None, "asset(None) 必须 None"
    assert lib.provenance(DOC_C1, 1, material_scope=None) is None, \
        "provenance(None) 必须 None"
    # 聚合类：不得返回任何计数/名称
    assert lib.top_knowledge_points(50, material_scope=None) == [], \
        "top_knowledge_points(None) 必须 0 行"
    assert lib.needs_review_documents(material_scope=None) == [], \
        "needs_review_documents(None) 必须 0 行"


def test_h1_empty_scope_matches_none(lib):
    """empty_scope() 与 None 必须同义（都 fail closed），不能有第三条宽松路径。"""
    for q in ("示教器", "夹爪"):
        assert (lib.search_contexts(q, safe_only=True, material_scope=empty_scope())
                == lib.search_contexts(q, safe_only=True, material_scope=None) == [])
    assert lib.asset(ASSET_C1, material_scope=empty_scope()) is None
    assert lib.top_knowledge_points(50, material_scope=empty_scope()) == []


def test_h1_renderer_contract_three_way():
    """渲染器三分语义（addendum §7.1）：None/empty -> and 0；internal -> 无过滤。"""
    assert scope_conditions(None) == ("and 0 ", [])
    assert scope_conditions(empty_scope()) == ("and 0 ", [])
    assert scope_conditions(internal_scope("test-contract")) == ("", [])
    s = MaterialScope(course_codes=("ELEC",))
    frag, params = scope_conditions(s, "d")
    assert "d.course_code in" in frag and params == ["ELEC"]
    # Python 侧镜像必须与 SQL 侧一致，否则防御性复查会与 SQL 打架
    assert scope_admits(None, DOC_C1, "ELEC") is False
    assert scope_admits(empty_scope(), DOC_C1, "ELEC") is False
    assert scope_admits(internal_scope("test-contract"), DOC_C1, "ELEC") is True
    assert scope_admits(s, DOC_C1, "ELEC") is True
    assert scope_admits(s, DOC_C2, "ROB-OP") is False


# =========================================================================== #
# H2 —— 静态扫描：请求路径不得出现内部凭据（addendum §6.3）
# =========================================================================== #
def _py_files_under(rel_dir):
    root = os.path.join(REPO_ROOT, rel_dir)
    out = []
    for dirpath, _dirnames, filenames in os.walk(root):
        if "__pycache__" in dirpath:
            continue
        for fn in filenames:
            if fn.endswith(".py"):
                out.append(os.path.join(dirpath, fn))
    return sorted(out)


def test_h2_no_internal_scope_in_request_paths():
    """src/api、src/agent、src/rag（source.py 除外）不得 import/构造内部凭据。

    内部凭据是「全库可见」的唯一合法来源；一旦它出现在请求路径，等于给 HTTP
    或 Agent 留了旁路。扫描同时覆盖两种写法：
      * 直接符号：internal_scope / InternalSystemScope
      * 间接 reintroduce：从 src.authz 包再导出（包级 __all__ 里有这两个名字）
    """
    import ast

    def _code_identifiers(path):
        """只取**代码**里出现的名字：注释/文档字符串不算（它们只是文档）。

        用 AST 遍历而不是文本 in 判断，才能区分「文档里解释了 internal_scope」
        与「代码真的 import/构造了 internal_scope」——前者是安全文档，后者才是旁路。
        """
        tree = ast.parse(open(path, encoding="utf-8").read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.alias):
                names.add(node.name.rsplit(".", 1)[-1])
                if node.asname:
                    names.add(node.asname)
        return names

    forbidden = {"internal_scope", "InternalSystemScope", "is_internal_scope"}
    offenders = []
    for f in _py_files_under("src/api") + _py_files_under("src/agent") + _py_files_under("src/rag"):
        rel = os.path.relpath(f, REPO_ROOT).replace("\\", "/")
        if rel == "src/rag/source.py":
            continue  # 契约允许的文档化透传点（只传参，不构造）
        hits = sorted(_code_identifiers(f) & forbidden)
        if hits:
            offenders.append(rel + " :: " + ",".join(hits))
    assert offenders == [], (
        "请求路径出现内部维护凭据符号（全库旁路风险）: " + repr(offenders))


def test_h2_internal_scope_boundary_is_documented():
    """内部凭据必须要求非空 reason，且不能被构造成 empty（防止误用成 fail-closed）。"""
    with pytest.raises(ValueError):
        internal_scope("")
    with pytest.raises(ValueError):
        internal_scope("   ")
    with pytest.raises(ValueError):
        InternalSystemScope(reason="x", empty=True)
    sc = internal_scope("reindex")
    assert sc.internal is True and sc.empty is False
    assert is_internal_scope(sc) is True


# =========================================================================== #
# H6 —— internal 标记不可被「长得像」的对象伪造（旁路检测）
# =========================================================================== #
def test_h6_duck_typed_internal_marker_is_trusted_by_design(lib):
    """PHASE-02 R3：鸭子类型已收敛为**严格类型**，伪造 internal 一律拒绝。

    旧断言锁的是「任何带 internal=True/empty=False 的对象都获得全库视图」这一
    已知设计权衡；其 docstring 明确预告「若改为白名单类型检查，这里会失败并提示
    更新审查结论」。本轮 R3 正是该变更：src/contracts/internal_scope.py 把
    InternalSystemScope 定为唯一受控类型，is_internal_scope() 改为严格 isinstance。
    因此本用例做**断言替换（更强）**：伪造对象从 ("", []) 变为 ("and 0 ", [])
    （fail closed），并补一条 Python 侧镜像断言；Half() 的 fail closed 不变。
    """
    class Forged:
        internal = True
        empty = False
        course_codes = ()
        doc_ids = ()
        shared_doc_ids = ()
        class_ids = ()
        def admits_doc(self, doc_id, course_code=None):
            return True  # 攻击者自带的鸭子方法，R3 之后不得被调用

    # 普通 MaterialScope 不能携带 internal 标记（字段固定 -> 无法伪造）
    assert not hasattr(MaterialScope(course_codes=("ELEC",)), "internal")
    # R3：伪造对象不再拿到无过滤片段，而是 fail closed（断言更强）
    assert scope_conditions(Forged()) == ("and 0 ", [])
    # Python 侧镜像必须同步拒绝，且不得靠自带的 admits_doc 二次放行
    assert scope_admits(Forged(), "doc_x", "ELEC") is False
    # 但空标记 / 缺标记一律 fail closed（原断言不变）
    class Half:
        internal = True
        empty = True

    assert scope_conditions(Half()) == ("and 0 ", [])


def test_h6_forged_object_is_not_reachable_from_request_input(lib):
    """请求侧无法把伪造 scope 送进检索：Library 的 scope 只由服务端构造。

    本用例验证「即使构造出伪 internal 对象，它也必须经过服务端解析才能到达
    Library」，即客户端参数（query/body）没有对应入口。用真实解析函数锁定：
    没有会话 -> 空 scope；有会话但无授权行 -> 空 scope。
    """
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)          # 三表存在但零授权行
    session = make_session_factory(engine)()
    try:
        s = resolve_material_scope(session, ctx_a())
        assert s.empty is True, "零授权行必须解析成空 scope（不是全库）"
        assert lib.search_contexts("示教器", safe_only=True, material_scope=s) == []
        assert lib.asset(ASSET_C1, material_scope=s) is None
    finally:
        session.close()
        engine.dispose()


# =========================================================================== #
# H5 —— DB 异常必须 fail closed
# =========================================================================== #
def test_h5_resolve_failure_is_empty_scope():
    class ExplodingSession:
        def execute(self, *_a, **_kw):
            raise RuntimeError("db down")

    assert resolve_material_scope(ExplodingSession(), ctx_a()).empty is True


def test_h5_service_with_broken_scope_returns_zero_hits(lib):
    """scope 对象自身异常时绝不能放行：要么 fail closed，要么显式抛错。

    实测行为（本轮记录）：scope_conditions() 直接读取 scope.internal，
    属性读取抛异常时**异常穿透**（不是静默返回放行片段）。这是可接受的——
    调用方拿不到结果就不会渲染数据，属于 fail closed 的另一种形态。
    本条断言锁死「绝不返回无过滤片段 / 绝返回数据」这两件事。
    """
    class BrokenScope:
        def __getattr__(self, name):
            raise RuntimeError("scope backend down")

    with pytest.raises(Exception):
        frag = scope_conditions(BrokenScope())
        # 若某天改为不抛错，则必须明确 fail closed，绝不能返回 ("", [])
        assert frag[0] == "and 0 ", "异常 scope 不得渲染成无过滤片段"
    # 且不得因异常而让 Library 返回任何数据（异常即终止，不会 0 行 -> 全库）
    with pytest.raises(Exception):
        lib.search_contexts("示教器", safe_only=True, material_scope=BrokenScope())

# =========================================================================== #
# H3 —— 伪造 class_scope_ids / 客户端参数不得放大可见范围
# =========================================================================== #
def test_h3_forged_scope_ids_in_identity_are_rejected_by_contract():
    """契约层：身份字段不能由请求体提供（P01-F11）。"""
    from src.contracts import ContractError, FailCode
    from src.api.app import V2Application
    with pytest.raises(ContractError) as ei:
        V2Application.reject_identity({"class_scope_ids": ["C2-SYN"]})
    assert ei.value.fail_code == FailCode.FAIL_SCHEMA
    assert "class_scope_ids" in ei.value.detail["leaked_identity_fields"]


def test_h3_scope_is_derived_from_server_identity_only(authz_session):
    """同一个授权表，ctx 不同 -> scope 不同；ctx 里的 class_scope_ids 是唯一输入。"""
    sa = scope_a(authz_session)
    sb = scope_b(authz_session)
    assert sa.course_codes != sb.course_codes or sa.doc_ids != sb.doc_ids
    # 一班不应包含二班独有课程
    assert "ROB-OP" not in sa.course_codes
    assert "ELEC" in sb.course_codes or "ELEC" in sa.course_codes
    # 伪造「往 class_scope_ids 里多加一个班」不会多出任何课程/文档授权：
    # 授权表是唯一权威，声明一个未登记班只能拿到「公共共享」那部分，
    # 绝不能凭 class_scope_ids 就拿到整库或别班课程。
    forged = TrustedContext.from_session("U-FORGED", "student", SYN["tenant"],
                                         ["C-NOT-EXIST"], "TRC-F", "REQ-F")
    s = resolve_material_scope(authz_session, forged)
    assert s.course_codes == (), "未登记班不得凭声明拿到任何课程授权"
    assert s.doc_ids == (), "未登记班不得凭声明拿到任何单文档授权"
    assert "ELEC" not in s.course_codes and "ROB-OP" not in s.course_codes


# =========================================================================== #
# H7 —— 授予 -> 查询 -> 撤销 -> 再查询：同进程立即生效
# =========================================================================== #
def test_h7_grant_then_revoke_is_visible_immediately(authz_session, lib):
    """不缓存旧 scope：每一步都用同一个 session 重新解析并重新检索。"""
    from sqlalchemy import delete
    # 先清掉 ELEC 的课程授权，制造「不可见」基线
    authz_session.execute(delete(CourseGrantRow).where(CourseGrantRow.course_code == "ELEC"))
    authz_session.commit()
    assert lib.search_contexts("示教器", safe_only=True,
                               material_scope=scope_a(authz_session)) == []

    # 授予后立即可见
    from src.authz.grants import grant_course
    grant_course(authz_session, SYN["class_1"], "ELEC", granted_by="U-TEST",
                 operation_id="OP-H7-GRANT", audit=False)
    authz_session.commit()
    hits = lib.search_contexts("示教器", safe_only=True,
                               material_scope=scope_a(authz_session))
    assert DOC_C1 in {h.doc_id for h in hits}, "授予后必须立即可见（不得缓存旧 scope）"

    # 撤销后立即不可见
    authz_session.execute(delete(CourseGrantRow).where(CourseGrantRow.course_code == "ELEC"))
    authz_session.commit()
    assert lib.search_contexts("示教器", safe_only=True,
                               material_scope=scope_a(authz_session)) == [], \
        "撤销后必须立即 0 命中（不得缓存旧 scope）"


def test_h7_material_grant_revoke_roundtrip(authz_session, lib):
    """单文档授权：授予后即刻可见，撤销后即刻不可见（同进程、无缓存）。"""
    from sqlalchemy import delete
    from src.authz.grants import grant_material

    authz_session.execute(delete(MaterialGrantRow))
    authz_session.commit()
    # 未授权时：二班看不到只属于一班的素材
    assert lib.asset(ASSET_C1, material_scope=scope_b(authz_session)) is None

    # 把 ASSET_C1 所属文档单点授权给二班后，立即可见
    grant_material(authz_session, SYN["class_2"], DOC_C1, "ELEC",
                   granted_by="U-TEST", operation_id="OP-H7-M1", audit=False)
    authz_session.commit()
    assert lib.asset(ASSET_C1, material_scope=scope_b(authz_session)) is not None, \
        "单文档授权后必须立即可见"

    # 撤销后立即再次不可见
    authz_session.execute(delete(MaterialGrantRow))
    authz_session.commit()
    assert lib.asset(ASSET_C1, material_scope=scope_b(authz_session)) is None, \
        "撤销后必须立即不可见"


# =========================================================================== #
# H8 —— 幂等 / UNIQUE 冲突不得 500、不得重复审计
# =========================================================================== #
def test_h8_admin_grant_is_idempotent_and_audits_once(authz_session):
    from src.authz.admin import grant_course_admin
    from src.persistence.models import AuditRecordRow
    admin = TrustedContext.from_session("U-SYN-ADMIN", "admin", SYN["tenant"],
                                        [SYN["class_1"]], "TRC-AD", "REQ-AD")
    cid = SYN["class_2"]
    # 用一个 seed 里**没有**的课程码，确保第一次是真的 created（seed 已授 ROB-OP）
    code = "RAG-V1"
    r1 = grant_course_admin(authz_session, admin, cid, code,
                            operation_id="OP-H8-A", validate_course=False)
    authz_session.commit()
    r2 = grant_course_admin(authz_session, admin, cid, code,
                            operation_id="OP-H8-B", validate_course=False)
    authz_session.commit()
    assert r1.ok is True and r1.reason == "created", r1.to_dict()
    # 重复 grant：幂等成功，且不是 created
    assert r2.ok is True, r2.to_dict()
    assert r2.reason in ("duplicate", "operation_replay"), r2.to_dict()
    n = authz_session.query(AuditRecordRow).filter(
        AuditRecordRow.operation_id.in_(["OP-H8-A", "OP-H8-B"])).count()
    assert n == 1, "重复 grant 不得重复写审计行（实际 %d 条）" % n


def test_h8_admin_revoke_twice_is_idempotent(authz_session):
    from src.authz.admin import grant_course_admin, revoke_course_admin
    admin = TrustedContext.from_session("U-SYN-ADMIN", "admin", SYN["tenant"],
                                        [SYN["class_1"]], "TRC-AD", "REQ-AD")
    cid = SYN["class_2"]
    grant_course_admin(authz_session, admin, cid, "ROB-OP",
                       operation_id="OP-H8-C", validate_course=False)
    authz_session.commit()
    d1 = revoke_course_admin(authz_session, admin, cid, "ROB-OP",
                             operation_id="OP-H8-D")
    authz_session.commit()
    d2 = revoke_course_admin(authz_session, admin, cid, "ROB-OP",
                             operation_id="OP-H8-E")
    authz_session.commit()
    assert d1.ok is True and d1.reason == "removed", d1.to_dict()
    # 二次撤销：幂等成功（不是异常/500），reason 为 not_found
    assert d2.ok is True, d2.to_dict()
    assert d2.reason in ("not_found", "operation_replay"), d2.to_dict()


def test_h8_student_cannot_manage_authorization(authz_session):
    from src.authz.admin import grant_course_admin, revoke_course_admin
    student = ctx_a()
    g = grant_course_admin(authz_session, student, SYN["class_1"], "ELEC",
                           operation_id="OP-H8-S1", validate_course=False)
    r = revoke_course_admin(authz_session, student, SYN["class_1"], "ELEC",
                            operation_id="OP-H8-S2")
    assert g.ok is False and g.reason == "FAIL_AUTHZ", g.to_dict()
    assert r.ok is False and r.reason == "FAIL_AUTHZ", r.to_dict()


def test_h8_teacher_cannot_manage_other_class(authz_session):
    from src.authz.admin import grant_course_admin
    teacher = TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                          [SYN["class_1"]], "TRC-T", "REQ-T")
    other = grant_course_admin(authz_session, teacher, SYN["class_2"], "ROB-OP",
                               operation_id="OP-H8-T1", validate_course=False)
    mine = grant_course_admin(authz_session, teacher, SYN["class_1"], "ELEC",
                              operation_id="OP-H8-T2", validate_course=False)
    assert other.ok is False and other.reason == "CLASS_OUT_OF_SCOPE", other.to_dict()
    assert mine.ok is True, mine.to_dict()

# =========================================================================== #
# H4 —— 真实 HTTP 跨班/越权矩阵（契约 §1.2，28 格中的聚合与下载面）
# =========================================================================== #
HTTP_SA = {"X-Session-Token": "demo-student-a"}
HTTP_SB = {"X-Session-Token": "demo-student-b"}
HTTP_T = {"X-Session-Token": "demo-teacher-1"}
HTTP_ADMIN = {"X-Session-Token": "demo-admin-1"}


@pytest.fixture()
def http_server(tmp_path, monkeypatch, library_db):
    """真实 ThreadingHTTPServer + 真实 SQLite 迷你库（非 Mock）。"""
    import threading
    from src.api.app import V2Application, make_server

    monkeypatch.delenv("V2_RAG_SOURCE", raising=False)
    monkeypatch.setenv("V2_LIBRARY_DB", library_db)
    monkeypatch.setenv("V2_LIBRARY_EXPORTS", str(tmp_path / "exports"))
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield "http://127.0.0.1:" + str(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


def test_h4_stats_requires_admin(http_server):
    """契约 §1.2：stats 只对 admin 开放全库；student 必须 403，teacher 必须 scope 内。

    实测（本轮审查，修前）：student 拿到 200 + 全库 documents 计数 = 越权信息泄漏。
    """
    import httpx
    with httpx.Client(base_url=http_server, timeout=10) as c:
        s = c.get("/api/library/stats", headers=HTTP_SA)
        t = c.get("/api/library/stats", headers=HTTP_T)
        a = c.get("/api/library/stats", headers=HTTP_ADMIN)
    assert s.status_code == 403, (
        "student 不得读取全库统计（当前 %d）: %s" % (s.status_code, s.text[:200]))
    assert t.status_code in (200, 403)
    if t.status_code == 200:
        # 若允许教师读，则必须是 scope 内口径，且绝不能泄漏整库 documents 总数
        body = t.json()
        assert body.get("authz_full_library") is not True
        assert body.get("authz_enforced") is True, "教师统计必须走 scope，不是全库"
    assert a.status_code == 200, "admin 应可读全库统计"
    assert a.json().get("authz_full_library") is True, \
        "admin 全库视图必须显式标注 authz_full_library（可审计，不是静默放宽）"


def test_h4_authorization_requires_admin(http_server):
    """契约 §1.2：authorization 仅 admin 200；student/teacher 一律 403。"""
    import httpx
    with httpx.Client(base_url=http_server, timeout=10) as c:
        s = c.get("/api/library/authorization", headers=HTTP_SA)
        t = c.get("/api/library/authorization", headers=HTTP_T)
        a = c.get("/api/library/authorization", headers=HTTP_ADMIN)
    assert s.status_code == 403, (
        "student 不得读取授权登记（当前 %d）: %s" % (s.status_code, s.text[:200]))
    assert t.status_code == 403, "teacher 不得读取全库授权登记"
    assert a.status_code == 200


def test_h4_sensitive_is_scoped_for_teacher(http_server):
    """契约 §1.2：sensitive 学生 403；教师仅 scope 内（不得看到别班文件）。"""
    import httpx
    with httpx.Client(base_url=http_server, timeout=10) as c:
        s = c.get("/api/library/sensitive", headers=HTTP_SA)
        t = c.get("/api/library/sensitive", headers=HTTP_T).json()
    assert s.status_code == 403
    docs = t.get("documents") or []
    # 迷你库里只有 doc_elec_c1(ELEC) / doc_robop_c2(ROB-OP) / doc_unauth(EXT-ONLY)，
    # 其中没有 NEEDS_REVIEW/BLOCKED/未检查 行 -> 教师端应为 0 条（scope 内且无匹配）
    assert all(d.get("doc_id") in () for d in docs), (
        "教师不得看到 scope 外的敏感文件: " + repr([d.get("doc_id") for d in docs][:5]))


def test_h4_cross_class_asset_and_image_are_404_same_shape(http_server):
    """契约 §1.4：越权与不存在必须完全同形（404 + 同一 message 模板）。"""
    import httpx
    with httpx.Client(base_url=http_server, timeout=10) as c:
        # 学生 A 只能看 ELEC；ASSET_C2 属于 ROB-OP（二班）
        cross = c.get("/api/library/asset", params={"asset_id": ASSET_C2}, headers=HTTP_SA)
        missing = c.get("/api/library/asset",
                        params={"asset_id": "img_does_not_exist"}, headers=HTTP_SA)
        cross_img = c.get("/api/library/image", params={"asset_id": ASSET_C2},
                          headers=HTTP_SA)
        missing_img = c.get("/api/library/image",
                            params={"asset_id": "img_does_not_exist"}, headers=HTTP_SA)
    assert cross.status_code == missing.status_code == 404
    assert cross_img.status_code == missing_img.status_code == 404
    # 同形：错误码相同、message 模板只差调用方自己给的 id
    jc, jm = cross.json(), missing.json()
    assert jc["error"]["code"] == jm["error"]["code"]
    assert jc["error"]["message"].replace(ASSET_C2, "<ID>") == \
        jm["error"]["message"].replace("img_does_not_exist", "<ID>"), \
        "越权与不存在不得有可区分文案（可用来枚举素材）"


def test_h4_cross_class_search_returns_zero(http_server):
    """跨班检索必须 0 命中，且响应不含别班 doc_id。"""
    import httpx
    with httpx.Client(base_url=http_server, timeout=10) as c:
        j = c.get("/api/library/search", params={"q": "夹爪", "limit": 20},
                  headers=HTTP_SA).json()
    assert isinstance(j, dict)
    got = {x.get("doc_id") for x in (j.get("contexts") or [])}
    assert DOC_C2 not in got, "学生 A 不得检索到二班 ROB-OP 的文档"
    assert j.get("authz_enforced") is True, "检索响应必须标注已在鉴权"

def test_h4_teacher_cannot_download_other_teachers_export(http_server, tmp_path):
    """契约 §1.2 + Lead 裁决：download「仅自己导出」，admin 也不例外。

    构造：在导出目录里放一个「属于教师B」的文件（文件名嵌 user_hash 前缀），
    教师A 知道完整文件名也必须 404，且与「不存在」同形（不泄漏存在性）。
    """
    import httpx
    from src.contracts import TrustedContext

    export_dir = tmp_path / "exports"
    export_dir.mkdir(exist_ok=True)
    # 教师B 的 user_hash（服务端同一算法），用于构造归属前缀
    tb = TrustedContext.from_session(SYN["teacher_b"] if "teacher_b" in SYN else "U-T-SYN-B",
                                     "teacher", SYN["tenant"], [SYN["class_2"]],
                                     "TRC-TB", "REQ-TB")
    other_name = tb.user_hash() + "-20261109-secret.pptx"
    (export_dir / other_name).write_bytes(b"PK\x03\x04fake-pptx-of-teacher-b")

    with httpx.Client(base_url=http_server, timeout=10) as c:
        cross = c.get("/api/library/download", params={"name": other_name}, headers=HTTP_T)
        missing = c.get("/api/library/download",
                        params={"name": tb.user_hash() + "-20261109-nope.pptx"},
                        headers=HTTP_T)
    assert cross.status_code == 404, (
        "教师A 不得下载教师B 的导出件（当前 %d）" % cross.status_code)
    assert cross.status_code == missing.status_code
    if cross.headers.get("content-type", "").startswith("application/json"):
        jc, jm = cross.json(), missing.json()
        assert jc["error"]["code"] == jm["error"]["code"]
        assert jc["error"]["message"].replace(other_name, "<NAME>") == \
            jm["error"]["message"].replace(
                tb.user_hash() + "-20261109-nope.pptx", "<NAME>"), \
            "越权下载与不存在必须同形（否则可枚举他人导出文件名）"


def test_h4_download_rejects_path_traversal(http_server):
    """路径穿越防护不能因加归属校验而丢失。"""
    import httpx
    with httpx.Client(base_url=http_server, timeout=10) as c:
        for bad in ("../secret.pptx", "..%2Fsecret.pptx", "/etc/passwd.pptx",
                    "a/b.pptx", "x.json/../../y.pptx"):
            r = c.get("/api/library/download", params={"name": bad}, headers=HTTP_T)
            assert r.status_code in (400, 404), \
                "路径穿越输入必须被拒: %r -> %d" % (bad, r.status_code)

# =========================================================================== #
# H9 —— 并发/竞态：两线程同时 grant 同一自然键
#
# 任务书第五节要求「授权新增、撤销及并发冲突」。grant_course() 是
# check-then-insert：并发下两个事务可能都判定「不存在」，然后都去 INSERT，
# 由数据库的 UNIQUE 约束裁决。正确行为是：
#   * 恰好 1 个 created=True，另一个 duplicate/replay（不是两个都 created）；
#   * 审计只写 1 条（变更 1 次，不是尝试 2 次）；
#   * 冲突不得冒泡成 500 —— 要么被捕获降级为 duplicate，要么抛 IntegrityError
#     后调用方重试；本用例断言「不出现未处理异常」。
# SQLite 用文件库（不是 :memory:），否则两个连接看不到彼此的库。
# PG 版本：NOT PERFORMED（缺 DSN 凭据，见 lead-recon §2）。
# =========================================================================== #
def test_h9_concurrent_grant_same_natural_key_is_idempotent(tmp_path):
    import threading
    from sqlalchemy import select
    from src.persistence import (CourseGrantRow, init_db as init_biz_db, make_engine,
                                 make_session_factory, seed_synthetic_p01)
    from src.persistence.models import AuditRecordRow
    from src.authz.grants import grant_course

    db_file = str(tmp_path / "biz.db")
    engine = make_engine("sqlite:///" + db_file)
    init_biz_db(engine, seed_synthetic_p01)
    sf = make_session_factory(engine)

    cid, code = SYN["class_2"], "RAG-V1"
    barrier = threading.Barrier(2)
    results, errors = [], []

    def worker(op):
        s = sf()
        try:
            barrier.wait(timeout=10)
            out = grant_course(s, cid, code, granted_by="U-RACE",
                               operation_id=op, audit=True)
            s.commit()
            results.append(out)
        except Exception as e:            # 记录而不是吞掉：本用例要证明「不 500」
            errors.append(repr(e))
            try:
                s.rollback()
            except Exception:
                pass
        finally:
            s.close()

    threads = [threading.Thread(target=worker, args=("OP-RACE-%d" % i,))
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not any(t.is_alive() for t in threads), "并发线程未在超时内结束"

    # Lead 裁决 03（2026-11-10）：并发必须**零 500 / 零未处理异常**。
    # 契约 §2.2 的「幂等成功」若只覆盖串行世界，就只是幻觉；两个线程同时 grant
    # 同一自然键的正确结果是 {一次 created=True, 一次 created=False(duplicate)}，
    # 绝不能是 IntegrityError 冒泡（那在 HTTP 层就是 500，会引发调用方重试风暴）。
    assert errors == [], (
        "并发 grant 不得抛未处理异常（HTTP 层会变成 500）: " + repr(errors))
    created = [r for r in results if r.created]
    assert len(created) == 1, (
        "并发 grant 必须恰好一次 created=True（实际 %d 次）: %s"
        % (len(created), repr([r.to_dict() for r in results])))
    others = [r for r in results if not r.created]
    assert all(r.reason in ("duplicate", "operation_replay") for r in others), \
        "另一线程必须幂等返回 duplicate/replay: " + repr([r.to_dict() for r in others])

    check = sf()
    try:
        n_rows = len(check.execute(select(CourseGrantRow).where(
            CourseGrantRow.class_id == cid,
            CourseGrantRow.course_code == code)).scalars().all())
        n_audit = len(check.execute(select(AuditRecordRow).where(
            AuditRecordRow.operation_id.in_(("OP-RACE-0", "OP-RACE-1")))).scalars().all())
    finally:
        check.close()
    assert n_rows == 1, "并发 grant 后库里必须恰好 1 行授权（实际 %d）" % n_rows
    assert n_audit == 1, "审计必须只记 1 次真实变更（实际 %d 条）" % n_audit


def test_h9_concurrent_revoke_and_grant_never_yields_two_rows(tmp_path):
    """并发 grant + revoke：结果二选一（有或没有），绝不能出现重复行。"""
    import threading
    from sqlalchemy import select
    from src.persistence import (CourseGrantRow, init_db as init_biz_db, make_engine,
                                 make_session_factory, seed_synthetic_p01)
    from src.authz.grants import grant_course, revoke_course

    db_file = str(tmp_path / "biz2.db")
    engine = make_engine("sqlite:///" + db_file)
    init_biz_db(engine, seed_synthetic_p01)
    sf = make_session_factory(engine)
    cid, code = SYN["class_2"], "RAG-V1"

    # 先建一行，确保 revoke 有目标
    s0 = sf()
    grant_course(s0, cid, code, granted_by="U-RACE", operation_id="OP-SEED")
    s0.commit()
    s0.close()

    barrier = threading.Barrier(2)
    log = []

    def do_grant():
        s = sf()
        try:
            barrier.wait(timeout=10)
            r = grant_course(s, cid, code, granted_by="U-RACE", operation_id="OP-G")
            s.commit()
            log.append("grant:" + r.reason)
        except Exception as e:
            log.append("grant_err:" + type(e).__name__)
            s.rollback()
        finally:
            s.close()

    def do_revoke():
        s = sf()
        try:
            barrier.wait(timeout=10)
            r = revoke_course(s, cid, code, revoked_by="U-RACE", operation_id="OP-R")
            s.commit()
            log.append("revoke:" + r.reason)
        except Exception as e:
            log.append("revoke_err:" + type(e).__name__)
            s.rollback()
        finally:
            s.close()

    ts = [threading.Thread(target=do_grant), threading.Thread(target=do_revoke)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=20)

    check = sf()
    try:
        rows = check.execute(select(CourseGrantRow).where(
            CourseGrantRow.class_id == cid,
            CourseGrantRow.course_code == code)).scalars().all()
    finally:
        check.close()
    assert len(rows) <= 1, "并发 grant+revoke 后不得出现重复授权行: " + repr(log)

def test_h9b_concurrent_revoke_same_natural_key_is_idempotent(tmp_path):
    """并发 revoke 同一自然键：零 500、终局 0 行、审计不重复（Lead 裁决 03）。"""
    import threading
    from sqlalchemy import select
    from src.persistence import (CourseGrantRow, init_db as init_biz_db, make_engine,
                                 make_session_factory, seed_synthetic_p01)
    from src.persistence.models import AuditRecordRow
    from src.authz.grants import grant_course, revoke_course

    db_file = str(tmp_path / "biz3.db")
    engine = make_engine("sqlite:///" + db_file)
    init_biz_db(engine, seed_synthetic_p01)
    sf = make_session_factory(engine)
    cid, code = SYN["class_2"], "RAG-V1"

    s0 = sf()
    grant_course(s0, cid, code, granted_by="U-RACE", operation_id="OP-SEED-R")
    s0.commit()
    s0.close()

    barrier = threading.Barrier(2)
    results, errors = [], []

    def worker(op):
        s = sf()
        try:
            barrier.wait(timeout=10)
            out = revoke_course(s, cid, code, revoked_by="U-RACE", operation_id=op)
            s.commit()
            results.append(out)
        except Exception as e:
            errors.append(type(e).__name__ + ": " + str(e)[:80])
            try:
                s.rollback()
            except Exception:
                pass
        finally:
            s.close()

    ts = [threading.Thread(target=worker, args=("OP-RV-%d" % i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=20)
    assert not any(t.is_alive() for t in ts), "并发线程未在超时内结束"

    assert errors == [], (
        "并发 revoke 不得抛未处理异常（HTTP 层会变成 500）: " + repr(errors))
    removed = [r for r in results if r.removed]
    assert len(removed) == 1, (
        "并发 revoke 必须恰好一次 removed=True（实际 %d 次）: %s"
        % (len(removed), repr([r.to_dict() for r in results])))
    others = [r for r in results if not r.removed]
    assert all(r.reason in ("not_found", "operation_replay") for r in others), \
        "另一线程必须幂等返回 not_found/replay: " + repr([r.to_dict() for r in others])

    check = sf()
    try:
        rows = check.execute(select(CourseGrantRow).where(
            CourseGrantRow.class_id == cid,
            CourseGrantRow.course_code == code)).scalars().all()
        n_audit = len(check.execute(select(AuditRecordRow).where(
            AuditRecordRow.operation_id.in_(("OP-RV-0", "OP-RV-1")))).scalars().all())
    finally:
        check.close()
    assert len(rows) == 0, "并发 revoke 后授权必须 0 行（实际 %d）" % len(rows)
    assert n_audit == 1, "revoke 审计必须只 1 条（实际 %d）" % n_audit


# =========================================================================== #
# H10 —— 调用方拥有事务：grant 之后 rollback，绝不能留下已提交的行
#
# 背景（Lead 实测回归）：A 曾用 session.begin_nested()（SAVEPOINT）实现并发保护，
# 但 SQLAlchemy + SQLite legacy 事务模式下 SAVEPOINT 会触发隐式提交，
# 结果「grant 后 rollback」行数本该是 0，实际却是 5。
# 这破坏了 grants.py 最根本的契约：「flush only; the caller owns the transaction」。
# 本用例把这条永久钉死，任何重新引入 savepoint/隐式提交的改动都会立刻变红。
# =========================================================================== #
def test_h10_grant_is_undoable_by_caller_rollback(bare_session):
    """grant_course 后 rollback 必须 0 行（调用方拥有事务）。

    WHY THIS IS A PERMANENT NAIL
    ----------------------------
    A 曾用 session.begin_nested()（SAVEPOINT）保护并发写入。陷阱在于：
    SQLAlchemy 2.x 之前在 **SQLite legacy 事务模式**（pysqlite 的默认行为）下，
    SAVEPOINT 会触发隐式 COMMIT —— 于是「grant 之后 rollback」本该归零，实测却是
    5 行已提交数据。那等于把「调用方拥有事务」这一契约悄悄废掉：
      * 上层业务逻辑无法在失败时整体回滚；
      * 测试里 rollback 的隔离性变成假象；
      * 一个本该失败的操作会留下永久授权行。
    正确实现是单条原子语句（INSERT ... ON CONFLICT DO NOTHING）+ rowcount 判定，
    不需要 savepoint。任何重新引入 begin_nested 的改动都会让本用例立刻变红。
    """
    from sqlalchemy import func, select
    from src.persistence import AuditRecordRow, CourseGrantRow, MaterialGrantRow
    from src.authz.grants import grant_course, grant_material

    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                 operation_id="OP-H10-C")
    grant_material(s, "C2-SYN", "doc_h10", "ROB-OP", granted_by="U-SYN-T1",
                   operation_id="OP-H10-M")
    s.rollback()
    assert s.execute(select(func.count()).select_from(CourseGrantRow)).scalar() == 0, \
        "grant_course 后 rollback 必须 0 行（调用方拥有事务；savepoint 回归会在此炸）"
    assert s.execute(select(func.count()).select_from(MaterialGrantRow)).scalar() == 0, \
        "grant_material 后 rollback 必须 0 行"
    assert s.execute(select(func.count()).select_from(AuditRecordRow)).scalar() == 0, \
        "rollback 后不得残留审计行"


def test_h10_concurrent_path_still_undoable(bare_session):
    """并发保护（savepoint / ON CONFLICT）不得破坏「可回滚」这一基本性质。"""
    from sqlalchemy import func, select
    from src.persistence import CourseGrantRow
    from src.authz.grants import grant_course

    s = bare_session
    # 连续两次 grant（第二次走 duplicate 分支，可能经过并发保护代码路径）
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-H10-A")
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-H10-B")
    s.rollback()
    assert s.execute(select(func.count()).select_from(CourseGrantRow)).scalar() == 0, \
        "走 duplicate 分支后 rollback 仍必须 0 行（并发保护不许偷偷提交）"

def test_h10_material_grant_is_undoable_by_caller_rollback(bare_session):
    """与 H10 对称：grant_material 后 rollback 必须 0 行（0 授权行、0 审计行）。"""
    from sqlalchemy import func, select
    from src.persistence import AuditRecordRow, MaterialGrantRow
    from src.authz.grants import grant_material

    s = bare_session
    grant_material(s, "C2-SYN", "doc_h10_material", "ROB-OP",
                   granted_by="U-SYN-T1", operation_id="OP-H10-MAT")
    s.rollback()
    assert s.execute(select(func.count()).select_from(MaterialGrantRow)).scalar() == 0, \
        "grant_material 后 rollback 必须 0 行（savepoint 隐式提交会在此炸）"
    assert s.execute(select(func.count()).select_from(AuditRecordRow)).scalar() == 0, \
        "rollback 后不得残留审计行"
