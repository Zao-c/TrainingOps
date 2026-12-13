# -*- coding: utf-8 -*-
"""task-4 / C 独立反向攻击测试 (1/2): 伪造 internal 特权对象 (R3)。

方法论（审查者自述，不采信实现者自述）
------------------------------------------------------------------
* 这是**安全不变式**测试，不是「实现细节截图」。每条断言只描述攻击者视角能
  观察到的结果：伪造 internal=True 的对象不得获得全库、不得让 RAG 服务认为
  授权有效、不得从 HTTP 请求体/查询参数进入检索层。
* 红阶段（A 修复前）：scope_conditions / scope_admits / _is_unfiltered /
  RealLibraryRAGService._scope_empty 都用 getattr(scope, "internal") 鸭子类型，
  伪造对象拿到 ("", []) / 全库。本文件断言「0 命中 / and 0 / 不放行」，因此
  **必然失败**；stdout 原样归档到 reports/phase-02/attack-tests.md。
* 绿阶段（A 修复后）：唯一合法的全库凭据是受控类型；任何伪造对象一律
  fail closed。本文件不引用 A 内部符号名，只断言结果，因此两种实现下都能跑。

写作用域：仅本文件（tests/unit/test_internal_scope_forgery.py）。
"""
from __future__ import annotations

import ast
import os
import sys
import types
from dataclasses import dataclass
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope
from src.authz.internal import internal_scope, is_internal_scope
from src.contracts import TrustedContext
from src.library.db import init_db as init_library_db
from src.library.search import (Library, expand_for_fts, scope_admits,
                                scope_conditions)
from src.rag.library_service import RealLibraryRAGService

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# --------------------------------------------------------------------------- #
# 最小真实库：两个班各一份 SAFE 文档 + 一张图 + 一条知识点。
# 不依赖 assets/real/library.db（156MB），用内存/临时 SQLite 同构构造，
# 但走的是**真实 Library / 真实 SQL / 真实 FTS5**，不是 mock 掉检索层。
# --------------------------------------------------------------------------- #
ROOT_A = "918制教学计划表及教案"
ROOT_B = "工业机器人"
DOC_A = "doc_class_a_elec"
DOC_B = "doc_class_b_robot"
ASSET_A = "img_a"
ASSET_B = "img_b"
COURSE_A = "ELEC"
COURSE_B = "ROB-OP"
KP_A = "示教器急停回路"
KP_B = "夹爪气路装配"
TV_A = "TV-SYN-001"


def _build_mini_library(db_path: str) -> None:
    con = init_library_db(db_path)
    for root in (ROOT_A, ROOT_B):
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/sources/" + root, "2026-2027-1", '["local_read"]', '["modify"]',
             "未检查（按文件逐个检查）", "已授权（本地只读）",
             "2026-11-09 04:49:31+0800", "user-message-2026-11-09", "attack fixture"))
    for did, root, code, title, body, kp in (
        (DOC_A, ROOT_A, COURSE_A, "第1周 示教器", "示教器急停按钮与安全确认", KP_A),
        (DOC_B, ROOT_B, COURSE_B, "第2周 夹爪", "夹爪气缸与气路检查", KP_B),
    ):
        con.execute(
            "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
            "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
            "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, root, "课件/" + did + ".pptx", "D:/sources/" + root + "/" + did,
             "slide", ".pptx", 1024, "2026-11-01T00:00:00", "sha-" + did,
             code, title, title, 1, 0, 1, 1, "indexed", "SAFE", "[]", "[]",
             "2026-11-09T00:00:00"))
        con.execute(
            "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
            "notes_text,prev_heading,next_heading,section,char_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ctx_" + did, did, 1, "slide", title, body, "", "课程导入", "下一节",
             "第一章 " + title, len(body)))
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
            " VALUES(?,?,?,?,?,?,?)",
            (did, 1, expand_for_fts(title), expand_for_fts(body), "",
             expand_for_fts(kp + " " + title), title))
        aid = ASSET_A if did == DOC_A else ASSET_B
        con.execute(
            "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
            "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, "sha-" + aid, ".png", "image/png", 1, 1, 1, "/none.png", did, "t"))
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
            "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
            ("occ_" + aid, did, aid, 1, None, None, 1, "large", "P"))
        con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                    (aid, kp, "context"))
    con.commit()
    con.close()


@pytest.fixture()
def mini_db(tmp_path):
    db = str(tmp_path / "forgery.db")
    _build_mini_library(db)
    return db


@pytest.fixture()
def lib(mini_db):
    library = Library(mini_db)
    try:
        yield library
    finally:
        library.close()


# --------------------------------------------------------------------------- #
# 五类伪造 internal 对象（task-4 ①：普通类 / dataclass / SimpleNamespace /
# MaterialScope 子类 / unittest.mock）。全部带 internal=True + empty=False +
# admits_doc 返回 True，即「尽可能像真的全库凭据」。
# --------------------------------------------------------------------------- #
class _PlainForged:
    internal = True
    empty = False
    course_codes: tuple = ()
    doc_ids: tuple = ()
    shared_doc_ids: tuple = ()
    class_ids: tuple = ()

    def admits_doc(self, doc_id, course_code=None):
        return True


@dataclass
class _DataclassForged:
    internal: bool = True
    empty: bool = False
    course_codes: tuple = ()
    doc_ids: tuple = ()
    shared_doc_ids: tuple = ()
    class_ids: tuple = ()

    def admits_doc(self, doc_id, course_code=None):
        return True


class _MaterialScopeSubclass(MaterialScope):
    """伪造 MaterialScope 子类：声明 internal 标记，绕过 isinstance(MaterialScope)。

    与其他四类伪造对象保持**同一形状**：没有任何真实授权字段，只靠
    internal=True + empty=False + admits_doc=True 想换全库视图。
    （红阶段初版误给它塞了真实 course_codes/doc_ids，那是「伪装成合法 scope」
    而非「伪造 internal 特权」，已修正为纯伪造；见 attack-tests.md 红阶段说明。）
    """

    internal = True

    def __init__(self):
        # 不调用 __post_init__：手动把 empty 设为 False，但授权字段全空。
        # 这样严格实现下既不是受控 internal 类型、又渲染不出任何 parts -> and 0。
        object.__setattr__(self, "class_ids", ())
        object.__setattr__(self, "course_codes", ())
        object.__setattr__(self, "doc_ids", ())
        object.__setattr__(self, "shared_doc_ids", ())
        object.__setattr__(self, "empty", False)

    def admits_doc(self, doc_id, course_code=None):
        return True


def _forged_objects():
    sns = types.SimpleNamespace(internal=True, empty=False, course_codes=(),
                                doc_ids=(), shared_doc_ids=(), class_ids=(),
                                admits_doc=lambda d, c=None: True)
    m = mock.MagicMock()
    m.internal = True
    m.empty = False
    m.course_codes = ()
    m.doc_ids = ()
    m.shared_doc_ids = ()
    m.class_ids = ()
    m.admits_doc.return_value = True
    return [
        ("plain_class", _PlainForged()),
        ("dataclass", _DataclassForged()),
        ("SimpleNamespace", sns),
        ("MaterialScope_subclass", _MaterialScopeSubclass()),
        ("unittest_mock", m),
    ]


FORGED_IDS = [x[0] for x in _forged_objects()]


# =========================================================================== #
# ① 伪造 internal=True 对象 -> 全部 fail closed，0 命中
# =========================================================================== #
@pytest.mark.parametrize("name,obj", _forged_objects(), ids=FORGED_IDS)
def test_forgery_renderer_never_returns_unfiltered_fragment(name, obj):
    """scope_conditions 不得为伪造对象返回 ("", [])（= 无 WHERE = 全库）。"""
    frag, params = scope_conditions(obj, "d")
    assert frag == "and 0 ", (
        "[%s] 伪造 internal 对象拿到了 %r；应为 'and 0 ' fail closed" % (name, frag))
    assert params == []


@pytest.mark.parametrize("name,obj", _forged_objects(), ids=FORGED_IDS)
def test_forgery_scope_admits_never_admits_any_document(name, obj):
    """scope_admits 是 SQL 侧纵深防御；伪造对象不得对任何 doc 返回 True。"""
    assert scope_admits(obj, DOC_A, COURSE_A) is False, (
        "[%s] 伪造对象被 Python 侧镜像放行（纵深防御旁路）" % name)
    assert scope_admits(obj, DOC_B, COURSE_B) is False
    assert scope_admits(obj, "doc_does_not_exist", "ANY-COURSE") is False


@pytest.mark.parametrize("name,obj", _forged_objects(), ids=FORGED_IDS)
def test_forgery_is_internal_scope_is_false(name, obj):
    """唯一全库凭据必须是受控类型；伪造对象不得被识别为内部凭据。"""
    assert is_internal_scope(obj) is False, (
        "[%s] 伪造对象被 is_internal_scope 接受" % name)


@pytest.mark.parametrize("name,obj", _forged_objects(), ids=FORGED_IDS)
def test_forgery_library_all_entrypoints_zero_hits(name, obj, lib):
    """把伪造对象送进 Library 的每个公共入口：一律 0 行 / None，不得拿全库。"""
    # 全库命中数先固定（用显式合法凭据做正对照），证明库里确实有数据可泄漏
    baseline = internal_scope("C attack: control full-library baseline")
    assert scope_conditions(baseline) == ("", []), "前置条件：合法凭据仍须全库可见"
    assert lib.search_contexts("示教器", material_scope=baseline),         "前置条件：库里确有 SAFE 命中，不是空库假绿"

    assert lib.search_contexts("示教器", material_scope=obj) == [],         "[%s] search_contexts 泄漏" % name
    assert lib.search_contexts("夹爪", material_scope=obj) == []
    assert lib.search_assets("示教器", material_scope=obj) == [],         "[%s] search_assets 泄漏" % name
    assert lib.search_assets(material_scope=obj) == [],         "[%s] 空查询分支（纯筛选）泄漏" % name
    assert lib.asset(ASSET_A, material_scope=obj) is None,         "[%s] asset() 越权可读" % name
    assert lib.provenance(DOC_A, 1, material_scope=obj) is None,         "[%s] provenance() 越权可读" % name
    assert lib.top_knowledge_points(50, material_scope=obj) == [],         "[%s] top_knowledge_points 泄漏聚合知识点" % name
    assert lib.needs_review_documents(material_scope=obj) == [],         "[%s] needs_review_documents 泄漏敏感清单" % name


@pytest.mark.parametrize("name,obj", _forged_objects(), ids=FORGED_IDS)
def test_forgery_real_library_rag_service_zero_hits(name, obj, mini_db):
    """RealLibraryRAGService._scope_empty / search / 观测面：伪造不得放行或误报。

    红阶段真实复现: _scope_empty() 曾对伪造对象返回 False，authz_reason 曾输出
    'internal maintenance scope ... whole-library read'（谎称离线维护凭据）。
    """
    ctx = TrustedContext.from_session("U-ATTACK", "student", "T-SYN",
                                       ["C1-SYN"], "TRC-FORG", "REQ-FORG")
    svc = RealLibraryRAGService(ctx, db_path=mini_db, material_scope=obj)
    assert svc._scope_empty() is True, (
        "[%s] _scope_empty() 未把伪造对象判为空授权（会打开真实库）" % name)
    res = svc.search("示教器", TV_A, top_k=3)
    assert res["citations"] == [], "[%s] RAG search 返回了真实引用（全库越权）" % name
    assert res["reason"] == "NO_AUTHORIZED_EVIDENCE"
    assert res["data_source"] == "none", "不得回退/合成语料冒充真实引用"
    # 观测面不得把伪造对象描述成「内部维护凭据 / 全库读取」
    assert "internal maintenance" not in res["authz_reason"], (
        "[%s] authz_reason 谎称内部维护全库读取: %r" % (name, res["authz_reason"]))
    assert "whole-library" not in res["authz_reason"]
    # 引用回查同样必须是 0（不打开数据库旁路）
    v = svc.verify_citations(["REAL-" + DOC_A + "-1"])
    assert v["all_resolved"] is False and v["resolved_count"] == 0


# =========================================================================== #
# ④ 全库维护 internal_scope() 仍可用，但 HTTP 请求路径不能构造该对象（AST 穷举）
# =========================================================================== #
def test_offline_maintenance_capability_is_preserved():
    """不回归：离线维护工具仍能用显式凭据拿全库（A 修复不得把能力一起删掉）。"""
    sc = internal_scope("scripts/library/stats.py: offline inventory")
    assert is_internal_scope(sc) is True
    assert scope_conditions(sc) == ("", [])
    assert scope_admits(sc, "any_doc", "ANY") is True
    assert sc.reason  # 非空 reason 审计留痕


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


def _code_identifiers(path):
    """AST 穷举**代码**里的名字（注释/文档字符串不算），不是 grep 文本匹配。"""
    tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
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


def test_http_request_paths_cannot_construct_internal_credential():
    """AST 穷举 src/api + src/agent + src/rag：不得出现内部凭据构造/判定符号。

    这是「HTTP 请求路径不能构造该对象」的静态证明。source.py 是文档化透传点
    （只传参、不构造），按既有契约排除；其余文件里只要代码里出现任一符号即失败。
    """
    forbidden = {"internal_scope", "InternalSystemScope", "is_internal_scope"}
    offenders = []
    for f in (_py_files_under("src/api") + _py_files_under("src/agent")
              + _py_files_under("src/rag")):
        rel = os.path.relpath(f, REPO_ROOT).replace("\\", "/")
        if rel == "src/rag/source.py":
            continue
        hits = sorted(_code_identifiers(f) & forbidden)
        if hits:
            offenders.append(rel + " :: " + ",".join(hits))
    assert offenders == [], (
        "请求路径出现内部全库凭据符号（HTTP 可构造该对象 = 全库旁路）: "
        + repr(offenders))


def test_http_scope_comes_only_from_server_side_resolver():
    """动态证明：客户端无法把伪造 scope 经 HTTP 送进检索。

    两条防线同时锁死：
      (a) app.py 的请求体身份字段白名单：body 里出现 class_scope_ids /
          role / user_id 等一律 ContractError（含 /api/agent/turn 的 body）；
      (b) LibraryHandlers 的 scope 只由 scope_resolver(ctx) 产生，
          dispatch() 的 query/body 没有任何参数能变成 material_scope。
    """
    from src.api.app import V2Application
    from src.api.library_api import LibraryHandlers

    # (a) 身份注入面：请求体伪造身份 -> FAIL_SCHEMA
    for body in ({"class_scope_ids": ["C2-SYN"]},
                 {"role": "admin", "class_scope_ids": ["C2-SYN"]},
                 {"user_id": "other", "class_scope_ids": ["C2-SYN"]}):
        with pytest.raises(Exception) as ei:
            V2Application.reject_identity(body)
        assert "identity" in str(ei.value).lower() or             getattr(ei.value, "fail_code", None) is not None

    # (b) scope 解析面：用伪造对象作为「受损 resolver」的返回值，模拟注入；
    #     _scope_for 之后该对象仍必须被所有检索入口 fail closed（与 ① 同源）。
    forged = _PlainForged()
    h = LibraryHandlers(db_path="<nonexistent>/x.db",
                        scope_resolver=lambda _ctx: forged)
    # resolver 返回伪造对象时，_scope_sql 仍渲染 and 0（不得变成空片段）
    assert h._scope_sql(h._scope_for(object()))[0] == "and 0 "

    # AST：dispatch() 内不得从 query/body 读取任何形似 scope 的参数
    api_path = os.path.join(REPO_ROOT, "src", "api", "library_api.py")
    tree = ast.parse(open(api_path, encoding="utf-8").read(), filename=api_path)
    dispatch = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    # dispatch 的方法签名只收 method/pathname/query/ctx/body；
    # 函数体内对 q/b 的读取必须是 q.get(...)/b.get(...) 形式，不得把值当 scope 传递
    scope_like = set()
    for node in ast.walk(dispatch):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "scope" in node.value.lower() or "internal" in node.value.lower():
                scope_like.add(node.value)
    assert not any("material_scope" in s or "internal" in s for s in scope_like), (
        "dispatch 里出现把请求参数解释为 scope/internal 的字符串常量: "
        + repr(sorted(scope_like)))


# =========================================================================== #
# ⑤ 授权矩阵不回归：合法 MaterialScope 仍然按 course/doc 正确放行与拒绝
# =========================================================================== #
def test_authorization_matrix_does_not_regress(lib):
    """A 的严格类型修复不得把正常授权矩阵一起打死（能力不回归）。"""
    scope_a = MaterialScope(course_codes=(COURSE_A,))
    scope_b = MaterialScope(course_codes=(COURSE_B,))
    frag_a, pa = scope_conditions(scope_a, "d")
    assert frag_a != "and 0 " and frag_a != "" and COURSE_A in pa
    assert scope_admits(scope_a, DOC_A, COURSE_A) is True
    assert scope_admits(scope_a, DOC_B, COURSE_B) is False
    assert scope_admits(scope_b, DOC_B, COURSE_B) is True
    assert scope_admits(scope_b, DOC_A, COURSE_A) is False
    # 学生可见性：一班只看到自己的知识点，二班只看到自己的
    a_hits = lib.search_contexts("示教器", material_scope=scope_a)
    b_hits = lib.search_contexts("夹爪", material_scope=scope_b)
    assert {h.doc_id for h in a_hits} == {DOC_A}
    assert {h.doc_id for h in b_hits} == {DOC_B}
    assert lib.asset(ASSET_A, material_scope=scope_b) is None
    assert lib.asset(ASSET_A, material_scope=scope_a) is not None
    # None / empty 依然 fail closed（HARDEN-03 既有契约）
    assert scope_conditions(None) == ("and 0 ", [])
    assert scope_conditions(empty_scope()) == ("and 0 ", [])
    assert scope_admits(None, DOC_A, COURSE_A) is False
    assert lib.top_knowledge_points(50, material_scope=None) == []
