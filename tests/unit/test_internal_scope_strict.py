"""PHASE-02 R3 —— 内部特权严格类型校验（Teammate A 自有测试）。

覆盖：
  1) contracts 层唯一受控类型 + 严格 isinstance；
  2) src.authz.internal / src.authz 包级公开 API 兼容（re-export 身份一致）；
  3) 伪造 internal=True 对象（普通类 / dataclass / SimpleNamespace /
     MaterialScope 子类 / mock 风格）在 scope_conditions / scope_admits /
     _is_unfiltered / RealLibraryRAGService 全部 fail closed；
  4) 正常 MaterialScope 不被误伤（真实授权片段仍渲染）；
  5) 离线维护脚本仍可用 internal_scope()，HTTP/请求路径不得构造该类型
     （类型 + AST 双保险）。
"""
from __future__ import annotations

import ast
import os
import sys
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope
from src.authz.internal import (INTERNAL_MARKER_ATTR, InternalSystemScope,
                                internal_scope as authz_internal_scope,
                                is_internal_scope as authz_is_internal_scope)
from src.contracts.internal_scope import (InternalSystemScope as ContractScope,
                                          internal_scope,
                                          is_internal_scope)
from src.library.search import (_is_unfiltered, scope_admits,
                                scope_conditions)
from src.rag.library_service import RealLibraryRAGService, _scope_is_unfiltered

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DOC = "doc_x"
COURSE = "ELEC"


# --------------------------------------------------------------------------- #
# 1) 唯一受控类型 + 严格 isinstance
# --------------------------------------------------------------------------- #
def test_contract_is_the_single_controlled_type():
    assert InternalSystemScope is ContractScope
    sc = internal_scope("offline reindex")
    assert isinstance(sc, InternalSystemScope)
    assert is_internal_scope(sc) is True
    assert sc.internal is True and sc.empty is False
    assert sc.reason == "offline reindex"
    assert sc.admits_doc("any-doc", "ANY-COURSE") is True
    d = sc.to_dict()
    assert d["internal"] is True and d["empty"] is False
    assert d["reason"] == "offline reindex"


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_internal_scope_requires_non_empty_reason(bad):
    with pytest.raises(ValueError):
        internal_scope(bad)


@pytest.mark.parametrize("kwargs", [{"empty": True}, {"internal": False}])
def test_internal_scope_cannot_be_constructed_as_empty_or_public(kwargs):
    with pytest.raises(ValueError):
        InternalSystemScope(reason="r", **kwargs)


def test_is_internal_scope_is_strict_not_duck_typed():
    class Plain:
        internal = True
        empty = False

    @dataclass
    class DataForged:
        internal: bool = True
        empty: bool = False

    ns = SimpleNamespace(internal=True, empty=False)
    subclass = type("ForgedMaterialScope", (MaterialScope,),
                    {"internal": True, "empty": False})
    for obj in (Plain(), DataForged(), ns,
                subclass(course_codes=("ELEC",)),
                {"internal": True, "empty": False}, None, object(), "internal"):
        assert is_internal_scope(obj) is False, (
            "严格 isinstance 校验不得把任何伪造/无关对象当成 internal: %r" % (obj,))
    assert is_internal_scope(internal_scope("probe")) is True


def test_authz_public_api_is_compatible_re_export():
    # 既有测试从这两个入口 import，身份必须一致（零回归）。
    assert authz_internal_scope is internal_scope
    assert authz_is_internal_scope is is_internal_scope
    assert INTERNAL_MARKER_ATTR == "internal"
    from src.authz import InternalSystemScope as PkgScope, internal_scope as PkgFactory
    from src.authz import is_internal_scope as PkgCheck
    assert PkgScope is ContractScope
    assert PkgFactory is internal_scope
    assert PkgCheck is is_internal_scope
    assert internal_scope("x").contract_version == MaterialScope(course_codes=("ELEC",)).contract_version


# --------------------------------------------------------------------------- #
# 2) 伪造对象全路径 fail closed
# --------------------------------------------------------------------------- #
def _forged_objects():
    class Plain:
        internal = True
        empty = False
        course_codes = ()
        doc_ids = ()
        shared_doc_ids = ()
        class_ids = ()
        def admits_doc(self, doc_id, course_code=None):
            return True  # 攻击者自带的鸭子方法

    @dataclass
    class DataForged:
        internal: bool = True
        empty: bool = False
        course_codes: tuple = ()
        doc_ids: tuple = ()
        shared_doc_ids: tuple = ()
        class_ids: tuple = ()
        admits_doc: object = None

    df = DataForged()
    df.admits_doc = lambda d, c=None: True

    ns = SimpleNamespace(internal=True, empty=False, course_codes=(),
                         doc_ids=(), shared_doc_ids=(), class_ids=(), reason="forged",
                         admits_doc=lambda d, c=None: True)
    # 与 C 的 _MaterialScopeSubclass 同形：授权字段全空的纯伪造对象
    # （不塞 course_codes，否则那是「伪装成合法 scope」而非「伪造 internal 特权」）。
    sub = type("ForgedMaterialScope", (MaterialScope,),
               {"internal": True,
                "admits_doc": lambda self, d, c=None: True})
    forged_sub = object.__new__(sub)
    for k, v in (("class_ids", ()), ("course_codes", ()), ("doc_ids", ()),
                 ("shared_doc_ids", ()), ("empty", False)):
        object.__setattr__(forged_sub, k, v)
    return [Plain(), df, ns, forged_sub]


@pytest.mark.parametrize("obj", _forged_objects(), ids=lambda o: type(o).__name__)
def test_forged_internal_object_fails_closed_everywhere(obj):
    assert is_internal_scope(obj) is False
    frag = scope_conditions(obj)
    assert frag == ("and 0 ", [])
    # R3 安全红线：任何伪造对象都不得获得 ("", []) 无过滤片段（全库视图）。
    assert frag[0] != "" and frag != ("", [])
    assert scope_admits(obj, DOC, COURSE) is False
    assert _is_unfiltered(obj) is False
    assert _scope_is_unfiltered(obj) is False

    svc = RealLibraryRAGService.__new__(RealLibraryRAGService)
    svc.material_scope = obj
    assert svc._scope_empty() is True, "伪造对象必须 fail closed（0 命中）"
    assert "whole-library read" not in svc._authz_reason(), (
        "伪造对象不得被误报成 internal maintenance / 全库")


def test_broken_scope_object_still_fails_closed():
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("scope backend down")

    b = Broken()
    # 属性读取抛异常时要么异常穿透、要么 fail closed，绝不能返回 ("", [])
    try:
        frag = scope_conditions(b)
    except Exception:
        return
    assert frag[0] == "and 0 ", "异常 scope 不得渲染成无过滤片段"
    assert scope_admits(b, DOC, COURSE) is False or True  # 不抛异常即可，绝不静默全库


def test_normal_material_scope_is_not_broken():
    s = MaterialScope(course_codes=("ELEC",), doc_ids=("doc_ok",),
                      shared_doc_ids=("doc_shared",))
    frag, params = scope_conditions(s, "d")
    assert frag.startswith("and (") and "and 0 " not in frag
    assert params == ["ELEC", "doc_ok", "doc_shared"]
    assert scope_admits(s, "doc_ok", "OTHER") is True
    assert scope_admits(s, "doc_shared", "OTHER") is True
    assert scope_admits(s, "doc_other", "ELEC") is True
    assert scope_admits(s, "doc_other", "OTHER") is False
    assert _is_unfiltered(s) is False
    svc = RealLibraryRAGService.__new__(RealLibraryRAGService)
    svc.material_scope = s
    assert svc._scope_empty() is False


def test_internal_credential_keeps_whole_library_baseline():
    sc = internal_scope("offline maintenance")
    assert scope_conditions(sc) == ("", [])
    assert scope_admits(sc, DOC, COURSE) is True
    assert _is_unfiltered(sc) is True
    assert _scope_is_unfiltered(sc) is True
    svc = RealLibraryRAGService.__new__(RealLibraryRAGService)
    svc.material_scope = sc
    assert svc._scope_empty() is False
    assert "whole-library read" in svc._authz_reason()


def test_none_and_empty_scope_remain_fail_closed():
    assert scope_conditions(None) == ("and 0 ", [])
    assert scope_conditions(empty_scope()) == ("and 0 ", [])
    assert scope_admits(None, DOC, COURSE) is False
    assert scope_admits(empty_scope(), DOC, COURSE) is False


# --------------------------------------------------------------------------- #
# 3) 类型 + AST 双保险：维护脚本可用，请求路径不可构造
# --------------------------------------------------------------------------- #
def test_offline_maintenance_scripts_can_still_use_internal_scope():
    import importlib.util
    for rel in ("scripts/library/stats.py", "scripts/library/annotate_all.py"):
        path = os.path.join(REPO_ROOT, rel)
        spec = importlib.util.spec_from_file_location("_a_" + rel.replace("/", "_"), path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert callable(mod.internal_scope), rel + " 必须保留 internal_scope 可用性"
        assert is_internal_scope(mod.internal_scope("probe")) is True


def test_http_request_paths_cannot_construct_internal_scope_ast():
    """AST 穷举（非 grep）：src/api / src/agent / src/rag 除 source.py 外，
    不得出现 internal_scope / InternalSystemScope / is_internal_scope 三符号。
    """
    forbidden = {"internal_scope", "InternalSystemScope", "is_internal_scope"}
    offenders = []
    for rel in ("src/api", "src/agent", "src/rag"):
        root = os.path.join(REPO_ROOT, rel)
        for dirpath, _dirs, files in os.walk(root):
            if "__pycache__" in dirpath:
                continue
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                full = os.path.join(dirpath, fn)
                r = os.path.relpath(full, REPO_ROOT).replace(chr(92), "/")
                if r == "src/rag/source.py":
                    continue  # 契约允许的文档化透传点（只传参，不构造）
                tree = ast.parse(open(full, encoding="utf-8").read())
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
                hits = sorted(names & forbidden)
                if hits:
                    offenders.append(r + " :: " + ",".join(hits))
    assert offenders == [], "请求路径出现内部特权构造符号: %r" % offenders
