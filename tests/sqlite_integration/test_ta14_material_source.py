# -*- coding: utf-8 -*-
"""TA-14：资料来源校验收口（独立验收 P1/P2）。

P1  配置 V2_LIBRARY_DB 后，列表可见但发布查默认库 -> 必须查同一份库
P2  文档未标注来源课程 -> 必须拒绝，不得用任务课程顶替
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, CreateTaskInput, FailCode, TaskStepInput, TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import MaterialRefRow
from src.persistence.seed import SYN
from src.tasks.publish import PublishService


def teacher():
    return TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-T", "REQ-T")


@pytest.fixture()
def alt_library(tmp_path, monkeypatch):
    """造一个独立资料目录并让 V2_LIBRARY_DB 指向它。

    目录里刻意放两份文档：一份有课程、一份没有 —— 正好对应两个 P 的边界。
    """
    path = str(tmp_path / "alt_library.db")
    con = sqlite3.connect(path)
    try:
        con.execute("create table documents (doc_id text primary key,"
                    " course_code text, title text)")
        con.execute("insert into documents values (?,?,?)",
                    ("doc_alt_ok", "ROB-OFL", "ok"))
        con.execute("insert into documents values (?,?,?)",
                    ("doc_alt_nocourse", "", "no course"))
        con.commit()
    finally:
        con.close()
    monkeypatch.setenv("V2_LIBRARY_DB", path)
    return path


@pytest.fixture()
def env(tmp_path):
    url = "sqlite:///" + str(tmp_path / "core.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    yield sf
    eng.dispose()


def _publish(sf, refs, course="ROB-OFL", op=""):
    pub = PublishService(sf)
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code=course, title="t", goal="g",
        steps=[TaskStepInput(title="s")], material_refs=refs))
    return pub.publish_task(teacher(), d["task_id"], operation_id=op)


# ---------------------------------------------------------------------------
# P1：配置的资料目录必须被发布校验使用
# ---------------------------------------------------------------------------
def test_configured_library_is_used_by_publish(env, alt_library):
    """V2_LIBRARY_DB 指向的库里存在 -> 发布必须成功（而不是查默认库拒绝）。"""
    out = _publish(env, ["DOC:doc_alt_ok"], op="OP-T14A")
    assert out["task_version_id"]


def test_configured_library_wins_over_default(env, alt_library):
    """默认库里没有的文档，只要配置库里有就必须放行 —— 证明确实查了配置库。"""
    from src.teaching.materials import resolve_library_path
    assert resolve_library_path() == alt_library, (
        "发布校验解析出的库必须是 V2_LIBRARY_DB 指定的那个，实际 %r"
        % (resolve_library_path(),))


def test_publish_and_listing_use_the_same_library(env, alt_library, monkeypatch):
    """资料列表与发布校验必须是同一份库（同一路径解析）。"""
    from src.api.library_api import LibraryHandlers
    from src.teaching.materials import resolve_library_path
    handlers_path = LibraryHandlers().db_path
    assert os.path.abspath(handlers_path) == os.path.abspath(resolve_library_path()), (
        "列表路由用 %r，发布校验用 %r —— 两个入口必须是同一份库"
        % (handlers_path, resolve_library_path()))


# ---------------------------------------------------------------------------
# P2：来源课程不可判定必须拒绝
# ---------------------------------------------------------------------------
def test_document_without_course_is_rejected(env, alt_library):
    """文档存在但未标注课程 -> 拒绝，绝不用任务课程顶替。"""
    with pytest.raises(ContractError) as ei:
        _publish(env, ["DOC:doc_alt_nocourse"], op="OP-T14B")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert "no recorded source course" in str(ei.value)


def test_rejected_source_leaves_no_material_rows(env, alt_library):
    """被拒后不得新增材料行（seed 基线 3）。"""
    with pytest.raises(ContractError):
        _publish(env, ["DOC:doc_alt_nocourse"], op="OP-T14C")
    with env() as s:
        rows = s.execute(select(MaterialRefRow)).scalars().all()
    assert len(rows) == 3, "不得新增材料行，实际 %d 条" % len(rows)


def test_task_without_course_cannot_publish_documents(env, alt_library):
    """任务本身没写课程时，无法与文档课程比对 -> 拒绝。"""
    with pytest.raises(ContractError) as ei:
        _publish(env, ["DOC:doc_alt_ok"], course="", op="OP-T14D")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert "no course to match" in str(ei.value)


def test_matching_course_still_works(env, alt_library):
    """课程一致时正常放行（防止过度拒绝）。"""
    out = _publish(env, ["DOC:doc_alt_ok", "EV-SYN-001"], op="OP-T14E")
    assert out["task_version_id"]


# ---------------------------------------------------------------------------
# 真实入口：列表路由与发布校验必须同库
# ---------------------------------------------------------------------------
def test_listing_route_and_publish_verifier_share_one_library(alt_library):
    """(P1 HTTP 回归) 列表路由与发布校验解析出的库路径必须相同。

    独立验收的做法是：在列表里看到文档、再拿同一文档去发布，得到 403。
    那条链路的根因就是两个入口各取一份路径，因此这里直接断言路径一致 ——
    它比"某次发布恰好成功"更稳定，也不依赖 HTTP 身份模式。
    真正的端到端发布见 test_configured_library_is_used_by_publish。
    """
    from src.api.library_api import LibraryHandlers
    from src.teaching.materials import resolve_library_path
    listing = LibraryHandlers().db_path
    verifying = resolve_library_path()
    assert os.path.abspath(listing) == os.path.abspath(verifying), (
        "列表路由用 %r，发布校验用 %r —— 两个入口必须是同一份库"
        % (listing, verifying))
    assert os.path.abspath(verifying) == os.path.abspath(alt_library)