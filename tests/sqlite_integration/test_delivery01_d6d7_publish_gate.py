# -*- coding: utf-8 -*-
"""DELIVERY-01 / D6 + D7：任务发布资格契约的验收测试。

覆盖 Lead 指定的全部条目：
  1. classify_question_scope 纯函数判定（course_knowledge / lesson_bound /
     None / 空串 / 非字符串）
  2. 课次绑定 + 真实库 + 未发布 version -> 拒绝（红绿：改前 200 / 改后拒绝）
  3. 课次绑定 + 真实库 + 已发布 version -> 通过
  4. published_tasks 表不存在 / 库打不开 -> fail closed（拒绝），不许放行
  5. 普通课程知识问答（不带 task_version_id）-> 不查任务，MaterialScope 照常生效
  6. D7：C2 用 TV-SYN-C2-001 -> 通过；C2 用 TV-SYN-OTHER-CLASS（负例）-> 拒绝
  7. 生产装配入口（build_rag_service）得到的服务 require_published_task 必须为 True
  8. 共享课件（all_classes）的可见性只由 MaterialScope 决定，不被发布闸门砍掉

测试用的库全部是**临时目录里的副本/迷你库**，绝不写入
assets/real/library.db（生产资产库只读）。
"""
from __future__ import annotations

from contextlib import closing
import json
import os
import shutil
import sqlite3
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.authz import MaterialScope, empty_scope
from src.authz.internal import internal_scope
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.rag.library_service import (DEFAULT_REQUIRE_PUBLISHED_TASK,
                                     ENV_REQUIRE_PUBLISHED_TASK,
                                     RealLibraryRAGService,
                                     resolve_require_published_task)
from src.rag.service import (QUESTION_SCOPE_COURSE_KNOWLEDGE,
                             QUESTION_SCOPE_LESSON_BOUND,
                             REASON_TASK_NOT_PUBLISHED,
                             PublishedTaskRegistry,
                             classify_question_scope)
from src.rag.source import build_rag_service
from tests.sqlite_integration._publish_fixture import SHARED_DOC, build_searchable_library

import importlib.util as _ilu

_spec = _ilu.spec_from_file_location(
    "_publish_fixture",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "_publish_fixture.py"))
_pf = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_pf)
C2_CLASS = _pf.C2_CLASS
C2_PUBLISHED_ID = _pf.C2_PUBLISHED_ID
C2_VERSION = _pf.C2_VERSION
DEFAULT_C1_PUBLISHED_ID = _pf.DEFAULT_C1_PUBLISHED_ID
DEFAULT_C1_VERSION = _pf.DEFAULT_C1_VERSION
WRONG_VERSION = _pf.WRONG_VERSION
ensure_published_tasks = _pf.ensure_published_tasks

REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

#: 未发布的合法语法版本（published_tasks 里永远没有它）。
UNPUBLISHED_TV = "TV-SYN-OTHER-CLASS"


def _ctx(classes=("C1-SYN",), user="U-D6D7"):
    return TrustedContext.from_session(user, Role.STUDENT, "TEN-SYN",
                                       list(classes), "TRC-D6D7", "REQ-D6D7")


# =========================================================================== #
# 1) 区分点：classify_question_scope 是唯一的纯函数开关
# =========================================================================== #
def test_classify_question_scope_is_the_single_switch():
    """两类问答的区分必须是一个可单测的纯函数，而不是散落的条件判断。"""
    assert classify_question_scope(None) == QUESTION_SCOPE_COURSE_KNOWLEDGE
    assert classify_question_scope("") == QUESTION_SCOPE_COURSE_KNOWLEDGE
    assert classify_question_scope("   ") == QUESTION_SCOPE_COURSE_KNOWLEDGE
    # 任何非空字符串都算课次绑定（未知取值不会降级成普通问答）
    assert classify_question_scope("TV-SYN-001") == QUESTION_SCOPE_LESSON_BOUND
    assert classify_question_scope("TV-NOT-EXIST") == QUESTION_SCOPE_LESSON_BOUND
    # 非字符串保守按课次绑定处理，交给下游拒绝，不静默降级
    assert classify_question_scope(123) == QUESTION_SCOPE_LESSON_BOUND
    assert classify_question_scope(object()) == QUESTION_SCOPE_LESSON_BOUND
    # 两个常量必须不同，否则「区分」形同虚设
    assert QUESTION_SCOPE_COURSE_KNOWLEDGE != QUESTION_SCOPE_LESSON_BOUND


# =========================================================================== #
# 2) PublishedTaskRegistry：查不到 = None（必须拒绝），查到空 = 未发布
# =========================================================================== #
def test_published_registry_unavailable_is_none_not_empty(tmp_path):
    """「无法确定」与「确定未发布」必须可区分：前者 None，后者空集合。"""
    assert PublishedTaskRegistry(None).published_classes("TV-X") is None
    assert PublishedTaskRegistry(str(tmp_path / "nope.db")).published_classes("TV-X") is None
    # 库存在但没有 published_tasks 表 -> 仍然是「无法确定」（fail closed）
    plain = tmp_path / "plain.db"
    con = sqlite3.connect(str(plain))
    con.execute("create table documents (doc_id text)")
    con.commit()
    con.close()
    assert PublishedTaskRegistry(str(plain)).published_classes("TV-X") is None


# =========================================================================== #
# 3) 红绿：课次绑定 + 真实库 + 未发布 -> 拒绝（改前 200 / 改后拒绝）
# =========================================================================== #
def test_lesson_bound_unpublished_task_is_rejected(tmp_path):
    """这是 D6 的核心红绿断言。

    红（修复前）：C2 用 TV-SYN-OTHER-CLASS 检索 -> 200 + resolved=true。
    绿（修复后）：同一身份同一 id -> ContractError(FAIL_NOT_FOUND)，
    与工具层 search_lesson_materials 的契约同源。
    """
    db = build_searchable_library(str(tmp_path / "lib.db"))
    # 只发布 C1 主课次；负例版本刻意不发布
    ensure_published_tasks(db, [(DEFAULT_C1_VERSION, "C1-SYN", DEFAULT_C1_PUBLISHED_ID)])

    svc = RealLibraryRAGService(_ctx(("C2-SYN",)), db_path=db,
                                material_scope=MaterialScope(course_codes=("ROB-OP",)),
                                require_published_task=True)
    with pytest.raises(ContractError) as ei:
        svc.search("轨迹规划", UNPUBLISHED_TV)
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND
    assert ei.value.detail["reason"] == REASON_TASK_NOT_PUBLISHED
    # 观测面如实记录拒绝原因
    assert svc.last_publish_check["reason"] == "NOT_PUBLISHED"


# =========================================================================== #
# 4) 绿：课次绑定 + 真实库 + 已发布 -> 通过
# =========================================================================== #
def test_lesson_bound_published_task_passes(tmp_path):
    db = build_searchable_library(str(tmp_path / "lib.db"))
    ensure_published_tasks(db, [(DEFAULT_C1_VERSION, "C1-SYN", DEFAULT_C1_PUBLISHED_ID)])
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=db,
                                material_scope=MaterialScope(
                                    course_codes=("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918")),
                                require_published_task=True)
    res = svc.search("示教器", DEFAULT_C1_VERSION, top_k=3)
    assert res["rag_publish_check"]["reason"] == "PUBLISHED_AND_AUTHORIZED"
    assert res["rag_require_published_task"] is True


# =========================================================================== #
# 5) fail closed：表不存在 / 库打不开 -> 拒绝，绝不保留旧口径
# =========================================================================== #
def test_missing_publish_table_fails_closed(tmp_path):
    """表缺失**不是**「无注册表所以放行」，而是「无法核实所以拒绝」。"""
    plain = tmp_path / "no_publish.db"
    con = sqlite3.connect(str(plain))
    con.execute("create table documents (doc_id text)")
    con.commit()
    con.close()
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=str(plain),
                                material_scope=MaterialScope(course_codes=("ELEC",)),
                                require_published_task=True)
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", DEFAULT_C1_VERSION)
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND
    assert svc.last_publish_check["reason"] == "PUBLISH_REGISTRY_UNAVAILABLE_FAIL_CLOSED"
    # 库根本不存在也一样拒绝
    svc2 = RealLibraryRAGService(_ctx(("C1-SYN",)),
                                 db_path=str(tmp_path / "gone.db"),
                                 material_scope=MaterialScope(course_codes=("ELEC",)),
                                 require_published_task=True)
    with pytest.raises(ContractError):
        svc2.search("示教器", DEFAULT_C1_VERSION)


# =========================================================================== #
# 6) 普通课程知识问答：不查任务发布，MaterialScope 照常生效
# =========================================================================== #
def test_course_knowledge_question_skips_publish_gate(tmp_path):
    """不带 task_version_id 的普通问答不承担任务发布契约。

    它仍然受 MaterialScope + SAFE + 班级课程授权约束 —— 没有任何一层被削弱。
    """
    db = build_searchable_library(str(tmp_path / "lib.db"))
    # 注意：这里**故意不建 published_tasks 表**
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=db,
                                material_scope=MaterialScope(course_codes=("ELEC",)),
                                require_published_task=True)
    # 空 task_version -> 普通问答路径，不触发发布闸门
    res = svc.search("示教器", "")
    assert res["rag_publish_check"]["question_scope"] == QUESTION_SCOPE_COURSE_KNOWLEDGE
    assert res["rag_publish_check"]["enforced"] is False
    # MaterialScope 仍然生效：ELEC 授权范围内才可能有引用
    assert res["citations"]
    assert all(c["course_code"] == "ELEC" for c in res["citations"])


# =========================================================================== #
# 7) D7：合法 C2 任务与负例分离
# =========================================================================== #
def test_d7_c2_legal_task_passes_and_negative_version_rejected(tmp_path):
    db = build_searchable_library(str(tmp_path / "lib.db"))
    # 发布 C1 主课次 + C2 合法课次；负例 TV-SYN-OTHER-CLASS 不发布
    ensure_published_tasks(db, [
        (DEFAULT_C1_VERSION, "C1-SYN", DEFAULT_C1_PUBLISHED_ID),
        (C2_VERSION, C2_CLASS, C2_PUBLISHED_ID),
    ])
    svc = RealLibraryRAGService(_ctx(("C2-SYN",)), db_path=db,
                                material_scope=MaterialScope(course_codes=("ROB-OP",)),
                                require_published_task=True)
    # 合法：TV-SYN-C2-001 已发布给 C2-SYN
    ok = svc.search("示教器", C2_VERSION, top_k=3)
    assert ok["rag_publish_check"]["reason"] == "PUBLISHED_AND_AUTHORIZED"
    assert ok["rag_publish_check"]["published_classes"] == [C2_CLASS]
    # 负例：TV-SYN-OTHER-CLASS 仍未发布 -> 拒绝（"错误课次"语义得以保留）
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", WRONG_VERSION)
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND
    # 两个版本必须是不同的标识，否则 D7 分离没有发生
    assert C2_VERSION != WRONG_VERSION


# =========================================================================== #
# 8) 生产装配入口必须开启闸门（防止有人改回去）
# =========================================================================== #
def test_production_assembly_enables_publish_gate():
    """app.py 的 /api/agent/turn 只从 build_rag_service 拿服务。

    因此这里锁定：生产装配得到的实例，require_published_task 必须为 True。
    这是 Lead 实测抓到的缺陷（曾经因为依赖默认值而实际为 False）的回归锁。
    """
    svc = build_rag_service("library", _ctx(("C1-SYN",)), db_path=REAL_DB,
                            material_scope=internal_scope("d6d7-probe"))
    assert svc.require_published_task is True, (
        "生产装配入口必须显式开启发布资格闸门；否则未发布 task_version "
        "仍能检索成功，D6 等于没修")
    # 显式覆盖仍然可用（运维需要关时必须写清楚）
    off = build_rag_service("library", _ctx(("C1-SYN",)), db_path=REAL_DB,
                            material_scope=internal_scope("d6d7-probe"),
                            require_published_task=False)
    assert off.require_published_task is False
    # 未知取值 fail closed（不猜、不回落默认）
    with pytest.raises(ContractError) as ei:
        build_rag_service("library", _ctx(("C1-SYN",)), db_path=REAL_DB,
                          material_scope=internal_scope("d6d7-probe"),
                          require_published_task="maybe")
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_switch_resolution_fails_closed_on_unknown_value():
    assert resolve_require_published_task(True) is True
    assert resolve_require_published_task(False) is False
    assert resolve_require_published_task(None, env={}) is DEFAULT_REQUIRE_PUBLISHED_TASK
    assert resolve_require_published_task(None, env={ENV_REQUIRE_PUBLISHED_TASK: "1"}) is True
    assert resolve_require_published_task(None, env={ENV_REQUIRE_PUBLISHED_TASK: "0"}) is False
    # 大小写与首尾空白做规范化（运维常见的 "TRUE " 应被接受）；
    # 真正的未知取值必须 fail closed，绝不猜、不回落默认。
    assert resolve_require_published_task(None, env={ENV_REQUIRE_PUBLISHED_TASK: "TRUE "}) is True
    for bad in ("maybe", "", "  ", "yes please", "2"):
        with pytest.raises(ContractError):
            resolve_require_published_task(None, env={ENV_REQUIRE_PUBLISHED_TASK: bad})


# =========================================================================== #
# 9) 共享课件不受发布闸门影响（任务书硬要求 5）
# =========================================================================== #
@pytest.mark.parametrize("authorized_snapshot", [
    False,
    pytest.param(True, marks=[
        pytest.mark.integration,
        pytest.mark.skipif(not os.path.isfile(REAL_DB), reason="authorized library.db not present"),
    ]),
])
def test_shared_material_survives_publish_gate(tmp_path, authorized_snapshot):
    """all_classes 共享文档是「全校公共资源」，不是「某课次的资料」。

    它是否可见只由 MaterialScope.shared_doc_ids 决定，**不受** published_tasks
    影响。这里用同一份真实库副本 + 显式共享 scope，验证共享文档仍可命中。
    """
    db = str(tmp_path / "lib.db")
    if authorized_snapshot:
        shutil.copyfile(REAL_DB, db)
        with closing(sqlite3.connect("file:" + db + "?mode=ro", uri=True)) as con:
            shared = [r[0] for r in con.execute(
                "select doc_id from material_shares where scope='all_classes'")]
        assert "doc_df530d4ea4f229c3" in shared, "真实库应存在公共共享文档"
    else:
        build_searchable_library(db)
        shared = [SHARED_DOC]
    # 只发布 C1；C2 的课次未发布
    ensure_published_tasks(db, [(DEFAULT_C1_VERSION, "C1-SYN", DEFAULT_C1_PUBLISHED_ID)])

    scope = MaterialScope(shared_doc_ids=tuple(shared))
    svc = RealLibraryRAGService(_ctx(("C2-SYN",)), db_path=db,
                                material_scope=scope,
                                require_published_task=True)
    # 普通问答（不绑定课次）：共享文档必须仍然可用
    res = svc.search("第1周 教师讲稿 电子技术", "")
    assert res["rag_publish_check"]["enforced"] is False
    hit_ids = {c["doc_id"] for c in res["citations"]}
    assert hit_ids, "共享课件必须仍然可检索（否则等于把库关死）"
    assert hit_ids <= set(shared), "共享问答只能命中共享文档"
