# -*- coding: utf-8 -*-
"""TA-11 / WP01-C 后续：doc_id 绑定与"授权撤销后实时失效"。

两个缺口（本轮修复前实测）：

  1. `material_refs` 没有 doc_id，授权只能按课程粗判，无法回答
     "这一条材料对应哪份文档、它还在授权内吗"。
  2. 更严重：撤销本班对某课程的授权后，**已发布版本仍返回材料**。
     `authorized=1` 是发布那一刻的快照，撤销之后它就是过期数据，
     学生会继续看到本班已无权访问的材料。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import revoke_course, revoke_material
from src.contracts import (
    ContractError, CreateTaskInput, TaskStepInput, TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import MaterialRefRow
from src.persistence.repository import TrainingRepository
from src.persistence.seed import SYN
from src.tasks.publish import PublishService

def _real_doc(course_code="ROB-OFL"):
    """从真实资料库取一个属于该课程的 doc_id（测试不该用虚构 ID）。

    TA-13：独立验收指出旧用例把虚构 doc_id 当正例，因而掩盖了
    "不存在的文档会被登记为已授权"这一缺陷。这里改为取真实文档。
    """
    from src.authz.admin import default_library_db_path
    from src.library.search import Library
    lib = Library(default_library_db_path())
    try:
        row = lib.con.execute(
            "select doc_id from documents where course_code=? limit 1",
            (course_code,)).fetchone()
    finally:
        lib.close()
    assert row is not None, "资料库里应有 %s 的文档" % course_code
    return str(row[0])


def teacher():
    return TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-T", "REQ-T")


def student():
    return TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-S", "REQ-S")


@pytest.fixture()
def env(tmp_path, publishing_library):
    url = "sqlite:///" + str(tmp_path / "doc.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    yield sf, PublishService(sf), TrainingRepository(sf)
    eng.dispose()


def _publish_no_material(sf, op="OP-NOMAT"):
    """发布一个不带材料的版本（用于手工注入历史材料行）。"""
    pub = PublishService(sf)
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code="ROB-OFL", title="t", goal="g",
        steps=[TaskStepInput(title="s")], material_refs=[]))
    return pub.publish_task(teacher(), d["task_id"], operation_id=op)


def _publish(sf, refs, course="ROB-OFL", op=""):
    pub = PublishService(sf)
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code=course, title="t", goal="g",
        steps=[TaskStepInput(title="s")], material_refs=refs))
    return pub.publish_task(teacher(), d["task_id"], operation_id=op)


# ---------------------------------------------------------------------------
# 1. doc_id 绑定
# ---------------------------------------------------------------------------
def test_doc_ref_records_its_doc_id(env):
    """DOC: 引用必须把 doc_id 落到表上，供后续精确判定。"""
    sf, _pub, _repo = env
    doc = _real_doc()
    out = _publish(sf, ["DOC:" + doc], op="OP-D1")
    with sf() as s:
        rows = s.execute(select(MaterialRefRow).where(
            MaterialRefRow.task_version_id == out["task_version_id"])).scalars().all()
    assert len(rows) == 1
    assert rows[0].doc_id == doc, (
        "DOC: 引用必须记录 doc_id，实际 %r" % (rows[0].doc_id,))


def test_synthetic_ref_has_empty_doc_id(env):
    """合成引用没有 doc_id —— 空值是有意义的状态，不是占位。"""
    sf, _pub, _repo = env
    out = _publish(sf, ["EV-SYN-001"], op="OP-D2")
    with sf() as s:
        rows = s.execute(select(MaterialRefRow).where(
            MaterialRefRow.task_version_id == out["task_version_id"])).scalars().all()
    assert len(rows) == 1
    assert (rows[0].doc_id or "") == "", "合成引用不得伪造 doc_id"


# ---------------------------------------------------------------------------
# 2. 授权撤销后实时失效（本轮的核心）
# ---------------------------------------------------------------------------
def test_revoking_course_hides_published_materials(env):
    """撤销课程授权后，已发布版本不得再下发该材料。"""
    sf, _pub, repo = env
    out = _publish(sf, ["EV-SYN-001"], op="OP-R1")
    assert len(repo.search_lesson_materials(student(), out["task_version_id"],
                                            "x", 5).evidences) == 1

    with sf() as s:
        revoke_course(s, SYN["class_1"], "ROB-OFL",
                      revoked_by="U-ADMIN", operation_id="OP-RV-C")
        s.commit()

    got = repo.search_lesson_materials(student(), out["task_version_id"], "x", 5)
    assert len(got.evidences) == 0, (
        "撤销后仍下发 %d 条材料 —— 学生能看到本班已无权访问的内容"
        % len(got.evidences))


def test_revoking_one_document_does_not_override_course_grant(env):
    """撤销**单文档**授权，不会让材料消失 —— 因为课程授权仍然覆盖它。

    这条用例最初写反了（我断言撤销后应消失），实测发现仍返回 2 条。查下来是对的：
    `admits_doc` 的语义是「单文档授权 **或** 课程授权」，只要本班还持有该课程的
    授权，其下文档就仍然可读。撤销单文档授权只是回到「仅靠课程授权」的状态。

    要验证「单文档撤销真的生效」，必须先撤销课程授权，再单独授权该文档
    —— 见下一条用例。
    """
    sf, _pub, repo = env
    from src.authz import grant_material
    doc = _real_doc()
    with sf() as s:
        grant_material(s, SYN["class_1"], doc, "ROB-OFL",
                       granted_by="U-ADMIN", operation_id="OP-G1")
        s.commit()

    out = _publish(sf, ["DOC:" + doc, "EV-SYN-001"], op="OP-R2")
    assert len(repo.search_lesson_materials(student(), out["task_version_id"],
                                            "x", 5).evidences) == 2

    with sf() as s:
        revoke_material(s, SYN["class_1"], doc,
                        revoked_by="U-ADMIN", operation_id="OP-RV-D")
        s.commit()

    got = repo.search_lesson_materials(student(), out["task_version_id"], "x", 5)
    assert len(got.evidences) == 2, (
        "课程授权仍在时，撤销单文档不应让材料消失（实际 %d 条）" % len(got.evidences))


def test_document_grant_alone_disappears_when_revoked(env):
    """仅靠**单文档授权**的材料，撤销后必须立即消失。"""
    sf, _pub, repo = env
    from src.authz import grant_material
    # 先撤掉课程授权，使 doc_only 只剩单文档授权这一条依据
    with sf() as s:
        revoke_course(s, SYN["class_1"], "ROB-OFL",
                      revoked_by="U-ADMIN", operation_id="OP-RV-C0")
        grant_material(s, SYN["class_1"], "doc_only", "ROB-OFL",
                       granted_by="U-ADMIN", operation_id="OP-G3")
        s.commit()

    # 带材料的发布需要课程授权，因此先用 DO: 之外的路径建版本：
    # 直接给版本写一条材料行更贴近"历史版本"的真实情形。
    from src.persistence.models import MaterialRefRow
    from sqlalchemy import select as _select
    out = _publish_no_material(sf)
    with sf() as s:
        s.add(MaterialRefRow(evidence_id=out["task_version_id"] + ":doc_only",
                             task_version_id=out["task_version_id"],
                             file_version="v1", locator="doc_only", summary="",
                             authorized=1, doc_id="doc_only"))
        s.commit()

    assert len(repo.search_lesson_materials(student(), out["task_version_id"],
                                            "x", 5).evidences) == 1

    with sf() as s:
        revoke_material(s, SYN["class_1"], "doc_only",
                        revoked_by="U-ADMIN", operation_id="OP-RV-D2")
        s.commit()

    got = repo.search_lesson_materials(student(), out["task_version_id"], "x", 5)
    assert len(got.evidences) == 0, (
        "仅靠单文档授权的材料，撤销后必须消失（实际 %d 条）" % len(got.evidences))

def test_regranting_restores_materials_without_republish(env):
    """重新授权后材料自动可见 —— 说明判定是实时的，不是一次性快照。"""
    sf, _pub, repo = env
    out = _publish(sf, ["EV-SYN-001"], op="OP-R3")

    with sf() as s:
        revoke_course(s, SYN["class_1"], "ROB-OFL",
                      revoked_by="U-ADMIN", operation_id="OP-RV-C2")
        s.commit()
    assert len(repo.search_lesson_materials(student(), out["task_version_id"],
                                            "x", 5).evidences) == 0

    from src.authz import grant_course
    with sf() as s:
        grant_course(s, SYN["class_1"], "ROB-OFL",
                     granted_by="U-ADMIN", operation_id="OP-G2")
        s.commit()
    assert len(repo.search_lesson_materials(student(), out["task_version_id"],
                                            "x", 5).evidences) == 1, (
        "重新授权后材料应恢复可见，无需重新发布")


def test_revoke_does_not_rewrite_the_historical_authorized_flag(env):
    """实时判定不得改写 `authorized` —— 那是"发布时是否通过校验"的历史事实。"""
    sf, _pub, _repo = env
    out = _publish(sf, ["EV-SYN-001"], op="OP-R4")
    with sf() as s:
        revoke_course(s, SYN["class_1"], "ROB-OFL",
                      revoked_by="U-ADMIN", operation_id="OP-RV-C3")
        s.commit()
    with sf() as s:
        rows = s.execute(select(MaterialRefRow).where(
            MaterialRefRow.task_version_id == out["task_version_id"])).scalars().all()
    assert rows and all(r.authorized == 1 for r in rows), (
        "authorized 记录的是发布时的事实，不应被读取侧的实时判定改写")
