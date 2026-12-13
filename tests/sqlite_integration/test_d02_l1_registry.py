# -*- coding: utf-8 -*-
"""V2-D02 / L1：任务发布记录与 RAG 注册表**数据源统一**的单元测试。

缺陷回顾（L1）
--------------
D-01 把教师发布写进**核心库**（SQLAlchemy published_tasks）；RAG 的发布资格
判定却读**资产库**（assets/real/library.db 的同名表）。两张表两个库、无同步
机制 -> 教师新发布任务后，学生就该课次提问会被 fail-closed 拒绝。

更深的根因（本文件重点锁定）
--------------------------
修复前第 1 层「班级白名单」来自**合成语料注册关系**：
    CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions()
实测 C1-SYN 只有 ['TV-SYN-001']。于是真实发布任务 TV-<hash> 在第 1 层就被
FAIL_AUTHZ 拦下，第 2 层发布闸门**一次都没被调用**（publish_check=None）。
即使把注册表数据源统一到核心库，新任务仍然进不来 —— 这是"修了也白修"的
最深层。本文件用 test_new_published_task_passes_layer1 锁定该修复。

为什么既有 D6/D7 测试没抓到
--------------------------
它们用 UNPUBLISHED_TV = "TV-SYN-OTHER-CLASS" 做负例，而该版本**在合成语料
里存在**（src/rag/seed.py 保留为负例），所以它能过第 1 层、走到第 2 层。
真实新发布任务的 TV-<hash> 在合成语料里不存在，第 1 层就拦了。
**测试负例与生产场景不同形** —— 这就是安全回归全绿却仍有洞的原因。

安全铁律（每条都有对应用例）
--------------------------
1. 未发布任务必须 fail-closed（不放宽）
2. 跨班必须 FAIL_AUTHZ（403，不退化 404，不因回退而放行）
3. 注册表不可用必须 fail-closed 且可诊断（不静默放行）
4. 草稿（status='draft'）绝不可见
5. 保留 MaterialScope 与 SAFE 过滤（本文件不放松任何 scope）

测试数据隔离
------------
全部使用 tmp_path 下的**独立临时库**（生产 SQLite 表结构与 FTS），
绝不写 assets/real/library.db 或生产核心库（铁律 5）。
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.authz import MaterialScope
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.persistence import (Base, make_engine, make_session_factory)
from src.persistence.models import PublishedTaskRow
from src.rag.library_service import RealLibraryRAGService
from src.rag.publish_registry import (AssetSqlitePublishRegistry,
                                      CoreSessionPublishRegistry,
                                      UnavailablePublishRegistry,
                                      build_publish_registry,
                                      REGISTRY_AVAILABLE,
                                      REGISTRY_UNAVAILABLE)
from src.rag.service import PublishedTaskRegistry
from tests.sqlite_integration._publish_fixture import build_searchable_library, ensure_published_tasks

REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

#: 与生产一致的 C1 课程授权（真实库里这些 course_code 有 SAFE 片段）。
C1_COURSES = ("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918")

#: 一个"新发布"的任务版本（合成语料里**不存在**，正是 L1 的场景）。
NEW_TV = "TV-L1NEW0001"
NEW_TV_C2 = "TV-L1NEWC2001"


def _ctx(classes=("C1-SYN",), user="U-L1-TEST"):
    return TrustedContext.from_session(user, Role.STUDENT, "TEN-SYN",
                                       list(classes), "TRC-L1", "REQ-L1")


def _scope(courses=C1_COURSES):
    return MaterialScope(course_codes=tuple(courses))


def _tmp_library(tmp_path):
    db = build_searchable_library(str(tmp_path / "library.db"))
    ensure_published_tasks(db)
    return db


def _core_session_factory(tmp_path, name="core.db"):
    """建一个真实的核心库（SQLAlchemy，含 published_tasks 表）。"""
    engine = make_engine("sqlite:///" + str(tmp_path / name).replace(chr(92), "/"))
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


def _publish_core(session_factory, task_version_id, class_id,
                  status="published", published_task_id=None):
    """在核心库写入一条发布行（模拟 D-01 的真实发布流程）。"""
    with session_factory() as s:
        s.add(PublishedTaskRow(
            task_version_id=task_version_id,
            published_task_id=published_task_id or ("PT-" + task_version_id),
            class_id=class_id,
            goal="L1 测试课次",
            steps_json="[]",
            material_refs_json="[]",
            version=1,
            status=status,
        ))
        s.commit()


# =========================================================================== #
# 1) 注册表接口语义：「确定未发布」与「无法确定」必须可区分
# =========================================================================== #
def test_registry_distinguishes_unpublished_from_unavailable(tmp_path):
    """None（无法确定）与 frozenset()（确定未发布）是两个不同结论。

    两者在下游都导致拒绝（fail closed），但对外诊断信息不同：
      * None -> publish_registry=unavailable（运维/配置问题）
      * frozenset() -> available + reason=NOT_PUBLISHED（正常业务结论）
    """
    # 不可用：没有数据源
    assert UnavailablePublishRegistry().published_classes("TV-X") is None
    # 不可用：库文件不存在
    assert AssetSqlitePublishRegistry(str(tmp_path / "nope.db")).published_classes("TV-X") is None
    # 不可用：库存在但没有 published_tasks 表
    plain = tmp_path / "plain.db"
    con = sqlite3.connect(str(plain))
    con.execute("create table documents (doc_id text)")
    con.commit()
    con.close()
    assert AssetSqlitePublishRegistry(str(plain)).published_classes("TV-X") is None
    # 确定未发布：真实库可读、表在、确实没有这一行 -> 空集
    asset = AssetSqlitePublishRegistry(_tmp_library(tmp_path))
    assert asset.published_classes("TV-NOT-EXIST-L1") == frozenset()
    assert asset.available() is True


def test_core_registry_reads_only_published_status(tmp_path):
    """核心库实现只认 status='published'：草稿绝不可见（安全关键）。

    D-01 的 create_task() 会写 status='draft' 且 task_version_id 为占位值。
    若不过滤 status，教师刚创建的草稿就会被当成"已发布"，学生即可检索到内容。
    """
    sf = _core_session_factory(tmp_path)
    _publish_core(sf, "TV-OK", "C1-SYN", status="published")
    _publish_core(sf, "TV-DRAFT-abc", "C1-SYN", status="draft")
    _publish_core(sf, "TV-ARCH", "C1-SYN", status="archived")
    reg = CoreSessionPublishRegistry(sf)
    assert reg.published_classes("TV-OK") == frozenset({"C1-SYN"})
    # 草稿与归档都不可见 -> 空集（确定不可见），不是 None
    assert reg.published_classes("TV-DRAFT-abc") == frozenset()
    assert reg.published_classes("TV-ARCH") == frozenset()
    assert reg.available() is True


def test_core_registry_treats_null_status_as_published(tmp_path):
    """status 为 None 视为 published（历史行语义，与 repository 口径一致）。

    迁移前的历史行没有 status 列值。把 None 当作草稿会让既有契约全部 404 ——
    那是把「缺省」误判成「未发布」。一行能出现在该表里的历史原因就是已发布。
    """
    sf = _core_session_factory(tmp_path)
    _publish_core(sf, "TV-LEGACY", "C1-SYN", status=None)
    reg = CoreSessionPublishRegistry(sf)
    assert reg.published_classes("TV-LEGACY") == frozenset({"C1-SYN"})


def test_asset_registry_filters_status_when_column_exists(tmp_path):
    """资产库若有 status 列，也必须只认 published（防草稿泄漏）。

    真实资产库是旧 8 列 schema（无 status 列），测试 fixture 建的表同样无该列，
    所以按**列存在性**决定是否过滤是历史兼容，不是放宽校验。
    但一旦某天资产库加了 status 列，草稿必须立刻不可见 —— 本用例锁定这点。
    """
    db = str(tmp_path / "with_status.db")
    con = sqlite3.connect(db)
    con.execute("create table published_tasks (task_version_id text, class_id text, status text)")
    con.execute("insert into published_tasks values ('TV-P','C1-SYN','published')")
    con.execute("insert into published_tasks values ('TV-D','C1-SYN','draft')")
    con.commit()
    con.close()
    reg = AssetSqlitePublishRegistry(db)
    assert reg.published_classes("TV-P") == frozenset({"C1-SYN"})
    assert reg.published_classes("TV-D") == frozenset()   # 草稿不可见


# =========================================================================== #
# 2) L1 核心红绿：新发布任务必须能过第 1 层并拿到授权引用
# =========================================================================== #
def test_new_published_task_passes_layer1_and_returns_citations(tmp_path):
    """★ L1 的核心断言：教师新发布的任务必须能被检索到。

    红（修复前）：第 1 层白名单来自合成语料（只有 TV-SYN-001），
      新任务 TV-L1NEW0001 -> FAIL_AUTHZ，publish_check=None（第2层没被调用）。
    绿（修复后）：核心库注册表命中 -> 第1层 decision=real_publish
      -> 第2层 PUBLISHED_AND_AUTHORIZED -> 返回 >=1 条可回查引用。

    这里同时断言"核心库读得到、资产库读不到"，证明统一数据源真的生效，
    而不是靠回退合成白名单假通过。
    """
    lib = _tmp_library(tmp_path)
    sf = _core_session_factory(tmp_path)
    _publish_core(sf, NEW_TV, "C1-SYN")
    core_reg = CoreSessionPublishRegistry(sf)

    # 数据源对照：核心库读得到，资产库读不到（这正是 L1 的缺陷形态）
    assert core_reg.published_classes(NEW_TV) == frozenset({"C1-SYN"})
    assert AssetSqlitePublishRegistry(lib).published_classes(NEW_TV) == frozenset()

    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=lib,
                                material_scope=_scope(),
                                require_published_task=True,
                                publish_registry=core_reg)
    res = svc.search("示教器", NEW_TV, top_k=3)
    # 第 1 层：新任务确实过了班级白名单（不是被回退放行）
    assert svc.last_layer1_check["decision"] == "real_publish"
    assert svc.last_layer1_check["enforced"] is True
    # 第 2 层：发布闸门也确认了
    assert res["rag_publish_check"]["reason"] == "PUBLISHED_AND_AUTHORIZED"
    # 结果：真的有引用（可回查），不是"沉默失败"
    assert len(res["citations"]) >= 1
    assert res["resolved"] is True


def test_same_task_rejected_when_registry_is_asset_only(tmp_path):
    """反向对照：同一新任务在"只读资产库"的旧装配下必须被拒绝。

    这条证明修复前的红是真实的（不是我们构造错了场景），也证明
    生产必须注入核心库注册表，否则 L1 依然存在。
    """
    lib = _tmp_library(tmp_path)
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=lib,
                                material_scope=_scope(),
                                require_published_task=True)
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", NEW_TV, top_k=3)
    # 第 1 层就拒绝（合成白名单里没有这个版本）
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert svc.last_layer1_check["decision"] == "denied"


# =========================================================================== #
# 3) fail-closed 不可放宽：未发布 / 注册表不可用
# =========================================================================== #
def test_unpublished_task_still_fails_closed(tmp_path):
    """未发布任务仍然拒绝（铁律：不可放宽）。

    这里用资产库注册表（确定未发布 -> 空集）验证：
    第 1 层回退合成白名单也找不到 -> FAIL_AUTHZ；
    换成已发布给本班但被 status='draft' 过滤的情形则由第 2 层拦。
    """
    lib = _tmp_library(tmp_path)
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=lib,
                                material_scope=_scope(),
                                require_published_task=True)
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", "TV-NEVER-PUBLISHED", top_k=3)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert svc.last_layer1_check["decision"] == "denied"


def test_registry_unavailable_fails_closed_without_synthetic_fallback(tmp_path):
    """注册表不可用 -> fail closed，**绝不**回退合成白名单放行。

    这是 Lead 裁决 Q1(c) 的硬约束：None 表示"注册表坏了/没配"，
    此时回退合成白名单等于用一份陈旧名单放行 —— 正是「未配置是最危险的情况」
    所禁止的。注意 TV-SYN-001 本来在合成白名单里，但注册表不可用时仍须拒绝。
    """
    lib = _tmp_library(tmp_path)
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=lib,
                                material_scope=_scope(),
                                require_published_task=True,
                                publish_registry=UnavailablePublishRegistry())
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", "TV-SYN-001", top_k=3)
    # 为什么是 FAIL_NOT_FOUND 而不是 FAIL_AUTHZ：
    #   "注册表不可用"是**无法核实**，不是"你无权"。既有 D6 契约
    #   （test_missing_publish_table_fails_closed）要求 FAIL_NOT_FOUND，
    #   与工具层 search_lesson_materials 同源。用 FAIL_AUTHZ 会把服务配置
    #   问题误报成权限问题 —— 那是另一种口径分叉。
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND
    detail = ei.value.detail
    # 可诊断：明确区分"注册表不可用"与"确定未发布"
    assert detail["publish_registry"] == "unavailable"
    assert detail["reason"] == "PUBLISH_REGISTRY_UNAVAILABLE_FAIL_CLOSED"
    assert detail["failure_kind"] == "PUBLISH_NOT_VERIFIED"
    # 第 1 层如实记录"不可用"，且**没有**回退合成白名单
    assert svc.last_layer1_check["decision"] == "registry_unavailable"
    # 与"确定未发布"必须可区分（这是 Lead 的硬性要求）
    assert detail["reason"] != "TASK_NOT_PUBLISHED"


# =========================================================================== #
# 4) 跨班不可因统一数据源而扩大权限（铁律 2）
# =========================================================================== #
def test_cross_class_published_task_is_403_not_404(tmp_path):
    """跨班：已发布给别班 -> FAIL_AUTHZ（403），不退化 404，不回退放行。

    这是 Lead 裁决 Q1(b) 的硬约束：若真实记录命中别班就回退合成白名单，
    跨班会意外通过 —— 那是安全倒退。C1 学生访问 C2 已发布任务必须 403。
    """
    lib = _tmp_library(tmp_path)
    sf = _core_session_factory(tmp_path)
    _publish_core(sf, NEW_TV_C2, "C2-SYN")
    core_reg = CoreSessionPublishRegistry(sf)

    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=lib,
                                material_scope=_scope(),
                                require_published_task=True,
                                publish_registry=core_reg)
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", NEW_TV_C2, top_k=3)
    # 403 而不是 404：明确告知"你无权"，不是"不存在"
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert ei.value.detail["reason"] == "PUBLISHED_TO_OTHER_CLASS"
    assert svc.last_layer1_check["decision"] == "denied"


def test_c1_c2_dual_class_isolation(tmp_path):
    """C1/C2 双班验证：各自看到自己的任务，互不串班。

    C1 学生查 C1 任务 -> 通过；C2 学生查 C2 任务 -> 通过；
    交叉访问 -> 均 FAIL_AUTHZ。这是任务书「C1/C2 双班验证」的直接断言。
    """
    lib = _tmp_library(tmp_path)
    sf = _core_session_factory(tmp_path)
    _publish_core(sf, NEW_TV, "C1-SYN")
    _publish_core(sf, NEW_TV_C2, "C2-SYN")
    core_reg = CoreSessionPublishRegistry(sf)

    c1 = RealLibraryRAGService(_ctx(("C1-SYN",), "U-C1"), db_path=lib,
                               material_scope=_scope(),
                               require_published_task=True,
                               publish_registry=core_reg)
    c2 = RealLibraryRAGService(_ctx(("C2-SYN",), "U-C2"), db_path=lib,
                               material_scope=MaterialScope(course_codes=("ROB-OP",)),
                               require_published_task=True,
                               publish_registry=core_reg)

    # 各自通过
    assert c1.search("示教器", NEW_TV, top_k=3)["resolved"] is True
    assert c2.search("示教器", NEW_TV_C2, top_k=3)["resolved"] is True
    assert c1.last_layer1_check["decision"] == "real_publish"
    assert c2.last_layer1_check["decision"] == "real_publish"

    # 交叉访问：均 403
    with pytest.raises(ContractError) as e1:
        c1.search("示教器", NEW_TV_C2, top_k=3)
    assert e1.value.fail_code is FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as e2:
        c2.search("示教器", NEW_TV, top_k=3)
    assert e2.value.fail_code is FailCode.FAIL_AUTHZ


# =========================================================================== #
# 5) 向后兼容：既有调用点与合成白名单回退逐字节不变
# =========================================================================== #
def test_published_task_registry_backward_compatible(tmp_path):
    """既有调用点 PublishedTaskRegistry(db_path) 必须继续按原样工作。

    这是不破坏既有测试的关键：不传 registry 时仍读资产库 sqlite。
    """
    lib = _tmp_library(tmp_path)
    reg = PublishedTaskRegistry(lib)
    # 真实资产库有 TV-SYN-001 -> C1-SYN 这一行历史数据
    assert reg.published_classes("TV-SYN-001") == frozenset({"C1-SYN"})
    assert reg.published_classes("TV-NOT-EXIST") == frozenset()
    # 注入形态：同一接口
    injected = PublishedTaskRegistry(registry=UnavailablePublishRegistry())
    assert injected.published_classes("TV-SYN-001") is None


def test_synthetic_allowlist_fallback_preserved(tmp_path):
    """合成课次仍走回退路径（既有演示与回归依赖，行为不变）。

    TV-SYN-001 在资产库有发布行，同时也在合成白名单里。
    注册表"确定未发布"时回退合成白名单的语义由 last_layer1_check 记录为
    synthetic_fallback —— 这是历史兼容，不是放宽。
    """
    lib = _tmp_library(tmp_path)
    # 用一个"确定查无"的注册表，让 TV-SYN-001 走回退分支
    class _EmptyRegistry:
        kind = "test_empty"
        db_path = None
        def published_classes(self, tv):
            return frozenset() if str(tv or "").strip() else None
        def describe(self):
            return {"registry_kind": self.kind, "status": "available", "reason": None}

    # 场景 A：闸门开启时，第 1 层回退合成白名单，但第 2 层仍会拒绝。
    # 这是**纵深防御**的直接证据：合成回退只解决"第 1 层别误拦"，
    # 绝不绕过第 2 层的真实发布核实。
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=lib,
                                material_scope=_scope(),
                                require_published_task=True,
                                publish_registry=_EmptyRegistry())
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", "TV-SYN-001", top_k=3)
    assert svc.last_layer1_check["decision"] == "synthetic_fallback"
    assert svc.last_layer1_check["enforced"] is True
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND
    # detail["reason"] 用既有的 REASON_TASK_NOT_PUBLISHED 常量（=TASK_NOT_PUBLISHED，
    # 被 test_lesson_bound_unpublished_task_is_rejected 锁定）；
    # 人类可读的 "NOT_PUBLISHED" 在 last_publish_check["reason"] 里。
    assert ei.value.detail["reason"] == "TASK_NOT_PUBLISHED"
    assert svc.last_publish_check["reason"] == "NOT_PUBLISHED"

    # 场景 B：闸门被**显式关闭**（离线对照口径）时，第 1 层沿用既有合成白名单
    # 判定（逐字节兼容既有测试：它们用无 published_tasks 表的迷你库），
    # 且如实标注 enforced=False + GATE_DISABLED_BY_SERVER_CONFIG，
    # 不声称已校验发布 —— 这正是 R-1 提到的歧义点，此处显式锁定 enforced=False。
    svc2 = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=lib,
                                 material_scope=_scope(),
                                 require_published_task=False,
                                 publish_registry=_EmptyRegistry())
    res = svc2.search("示教器", "TV-SYN-001", top_k=3)
    assert svc2.last_layer1_check["decision"] == "synthetic_fallback"
    assert svc2.last_layer1_check["enforced"] is False
    assert res["rag_publish_check"]["reason"] == "GATE_DISABLED_BY_SERVER_CONFIG"


# =========================================================================== #
# 6) 装配：build_publish_registry / build_rag_service 的注入优先级
# =========================================================================== #
def test_build_publish_registry_precedence(tmp_path):
    """装配选择逻辑：session_factory > db_path > 不可用；prefer=asset 强制资产库。"""
    sf = _core_session_factory(tmp_path)
    # 有 session_factory -> 核心库（生产权威源）
    assert isinstance(build_publish_registry(sf), CoreSessionPublishRegistry)
    # 只有 db_path -> 资产库（兼容路径）
    assert isinstance(build_publish_registry(None, db_path=REAL_DB),
                      AssetSqlitePublishRegistry)
    # 都没有 -> 显式不可用（fail closed 且可诊断）
    assert isinstance(build_publish_registry(None), UnavailablePublishRegistry)
    # prefer=asset 强制资产库（即使给了 session_factory）
    assert isinstance(build_publish_registry(sf, db_path=REAL_DB, prefer="asset"),
                      AssetSqlitePublishRegistry)


def test_build_rag_service_injects_core_registry(tmp_path):
    """生产装配入口：传 session_factory 后服务用的是核心库注册表。

    这是 app.py 接线后 L1 真正修复的关键 —— 若装配仍回落资产库，
    新发布任务依旧查不到（等于没修）。这里断言注册表类型与真实读取结果。
    """
    from src.rag.source import build_rag_service
    lib = _tmp_library(tmp_path)
    sf = _core_session_factory(tmp_path)
    _publish_core(sf, NEW_TV, "C1-SYN")

    svc = build_rag_service("library", _ctx(("C1-SYN",)), db_path=lib,
                            material_scope=_scope(),
                            publish_session_factory=sf)
    # 生产装配必须开启闸门（既有回归锁，不重复解释）
    assert svc.require_published_task is True
    # 注册表确实是核心库实现，且能读到新发布任务
    assert isinstance(svc._publish_registry, CoreSessionPublishRegistry)
    assert svc._publish_registry.published_classes(NEW_TV) == frozenset({"C1-SYN"})
    # 端到端：检索成功且第 1 层走的是真实发布
    res = svc.search("示教器", NEW_TV, top_k=3)
    assert svc.last_layer1_check["decision"] == "real_publish"
    assert len(res["citations"]) >= 1
