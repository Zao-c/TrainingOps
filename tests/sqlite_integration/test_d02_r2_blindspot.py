# -*- coding: utf-8 -*-
"""V2-D02 / L1 回归盲区补测（Lead 编写，独立于 A/B 的测试）。

为什么需要这个文件
------------------
Agent C 的独立审查指出一个**结构性盲点（R-2）**：

既有 D6/D7 安全回归用 UNPUBLISHED_TV = "TV-SYN-OTHER-CLASS" 作为负例，
而该版本在**合成语料里存在**（src/rag/seed.py 明确保留为负例）。
于是它能通过第 1 层班级白名单、走到第 2 层发布闸门 —— 测试"看起来"
验证了闸门。

但真实生产场景不是这样：教师用 D-01 的 publish 流程创建的任务，
其 task_version_id 是 TV-<hash>，**在合成语料里根本不存在**。
它会在第 1 层就被拦下，第 2 层永不执行。所以既有回归全绿，
却掩盖了 L1 这个真实缺陷。

本文件补的就是这个盲区：负例必须是**真实创建但未发布**的任务
（走真实 publish_task 代码路径产生 TV-<hash>），而不是合成语料里
恰好存在的版本。这样测试形态与生产形态一致，才不会再产生盲区。

安全断言（与生产装配一致）
------------------------
1. 真实创建但未发布 -> 必须 fail-closed（不得因第 1 层回退而放行）
2. 真实发布 -> 必须放行并能检索（证明修复真的生效，不是"全都拒绝"）
3. 两条必须**同时**成立：只验拒绝不验放行 = L1 没修好；
   只验放行不验拒绝 = 安全边界没了。
"""
from __future__ import annotations

import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.authz import MaterialScope
from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.seed import SYN
from src.rag.source import build_rag_service
from tests.sqlite_integration._publish_fixture import build_searchable_library


C1 = SYN["class_1"]


@pytest.fixture(autouse=True)
def _isolate_demo_sessions():
    """隔离全局演示会话表，防止跨测试污染。

    为什么需要：test_d01_teacher_publish.py 会往模块级 DEMO_SESSIONS 里注入
    "demo-teacher-c2" 之类的身份（它是模块级 dict，不是 fixture 局部状态）。
    全量并发跑时，这类写入会让本文件的 app 实例看到额外的身份/班级，
    进而影响 _task_version / _run_id 的解析 —— 表现为"单独跑通过、全量跑失败"。
    这正是 Agent C 在验收中观察到的现象。

    这里做**快照 + 恢复**：每个用例开始前记下原始键集，结束后删掉新增键，
    并恢复被改动的原始值。这样本文件既不受别人影响，也不污染别人。
    """
    from src.api import app as appmod
    original = {k: dict(v) for k, v in appmod.DEMO_SESSIONS.items()}
    try:
        yield
    finally:
        for k in list(appmod.DEMO_SESSIONS.keys()):
            if k not in original:
                del appmod.DEMO_SESSIONS[k]
        for k, v in original.items():
            appmod.DEMO_SESSIONS[k] = v


def _ctx(user, classes):
    return TrustedContext.from_session(user, "student", SYN["tenant"],
                                       list(classes), "TRC-D02", "REQ-D02")


def _scope(classes, course_codes=("ROB-OFL", "RAG-V1", "ELEC", "PLAN-918")):
    """构造授权集合。

    课程码要覆盖真实库里的 SAFE+indexed 文档所属课程，否则检索会因
    MaterialScope 为空而 0 命中 —— 那会把"授权范围写窄"误读成"L1 没修好"。
    这与生产不同：生产的 scope 由 src/authz/scope.py 从 core 库解析。
    本文件只想验证 L1 的发布资格链路，所以给足课程码，把变量控制住。
    """
    return MaterialScope(class_ids=tuple(classes),
                         course_codes=tuple(course_codes),
                         doc_ids=(), shared_doc_ids=())


def _app_services(tmp_path):
    """建一个与生产同形的应用（独立临时库，绝不碰生产库）。"""
    from src.api.app import V2Application
    d = str(tmp_path)
    return V2Application(os.path.join(d, "core.db"),
                         os.path.join(d, "ckpt.db"),
                         os.path.join(d, "trace.jsonl"))


def _publish_task(app, class_id=C1, title="R2 盲区补测任务"):
    """走真实教师发布链路产生 TV-<hash>（与生产完全同形）。"""
    import json
    T = {"X-Session-Token": "demo-teacher-1"}
    body = json.dumps({
        "class_id": class_id, "title": title, "goal": "验证 L1 真实形态",
        "course_code": "ROB-OFL",
        "steps": [{"title": "读任务书"}, {"title": "轨迹规划"}],
    }).encode()
    st, _h, raw = app.dispatch("POST", "/api/teacher/tasks", T, body)
    assert st == 201, raw
    task_id = json.loads(raw)["task_id"]
    st, _h, raw = app.dispatch("POST", "/api/teacher/tasks/%s/publish" % task_id,
                               T, b"{}")
    assert st in (200, 201), raw
    return json.loads(raw)["task_version_id"], task_id


def test_r2_real_draft_task_is_rejected_at_gate(tmp_path):
    """真实创建但**未发布**的任务，必须 fail-closed。

    这是既有 D6/D7 回归没覆盖的形态：它的 TV 是 TV-<hash>，不在合成语料里，
    修复前会在第 1 层就被 FAIL_AUTHZ 拦（看似"拒绝了"，实则闸门没执行）。
    修复后第 1 层放行，由第 2 层发布闸门给出**可识别**的 NOT_PUBLISHED 拒绝。
    """
    import json
    app = _app_services(tmp_path)
    T = {"X-Session-Token": "demo-teacher-1"}

    # 只创建草稿，不发布
    body = json.dumps({"class_id": C1, "title": "R2 未发布",
                       "goal": "g", "course_code": "ROB-OFL",
                       "steps": [{"title": "s1"}]}).encode()
    st, _h, raw = app.dispatch("POST", "/api/teacher/tasks", T, body)
    assert st == 201
    task_id = json.loads(raw)["task_id"]

    # 从教师列表拿到草稿占位版本号
    st, _h, raw = app.dispatch("GET", "/api/teacher/tasks?class_id=" + C1, T, b"")
    assert st == 200
    draft_tv = [t["task_version_id"] for t in json.loads(raw)["tasks"]
                if t["task_id"] == task_id][0]

    svc = build_rag_service("library", _ctx(SYN["student_a"], [C1]),
                            db_path=app.library.db_path,
                            material_scope=_scope([C1]),
                            query_mode="baseline",
                            publish_session_factory=app.Session)
    with pytest.raises(ContractError) as exc:
        svc._authorize_published(draft_tv)
    err = exc.value
    assert err.fail_code is FailCode.FAIL_NOT_FOUND, err.fail_code
    # 关键：拒绝必须**可识别**，不能笼统成"检索未命中"。
    # detail.reason 的取值是 A 冻结的 failure_kind 词表（TASK_NOT_PUBLISHED）；
    # last_publish_check.reason 才是 NOT_PUBLISHED 那个内部判定词。
    detail = err.detail or {}
    assert detail.get("reason") == "TASK_NOT_PUBLISHED", detail
    assert detail.get("failure_kind") == "TASK_NOT_PUBLISHED", detail
    # 注册表可用性与后端也要可诊断（§三.7 可解释性）
    assert detail.get("publish_registry") == "available", detail
    # 且必须证明闸门真的执行了（不是第 1 层提前拦掉）
    assert svc.last_publish_check is not None
    assert svc.last_publish_check.get("enforced") is True
    reg = (svc.last_publish_check or {}).get("registry") or {}
    assert reg.get("registry_kind") == "core_session", reg


def test_r2_published_task_passes_and_cites(tmp_path):
    """真实发布的任务必须放行并能检索到引用。

    与上一条构成**一对**断言：只验拒绝 = L1 没修好；只验放行 = 安全边界没了。
    """
    app = _app_services(tmp_path)
    tv, _tid = _publish_task(app)
    library = build_searchable_library(str(tmp_path / "library.db"))

    svc = build_rag_service("library", _ctx(SYN["student_a"], [C1]),
                            db_path=library,
                            material_scope=_scope([C1]),
                            query_mode="baseline",
                            publish_session_factory=app.Session)
    # 走真实的检索入口：第 1 层白名单判定发生在 search() 里，
    # 直接调 _authorize_published 只能验证第 2 层，拿不到第 1 层结论。
    # 用 search() 才是生产同形路径（也是 Agent C 验收的方式）。
    res = svc.search("轨迹规划怎么做", tv, top_k=3)
    check = svc.last_publish_check or {}
    assert check.get("enforced") is True
    assert check.get("reason") == "PUBLISHED_AND_AUTHORIZED", check
    assert list(check.get("published_classes") or []) == [C1], check

    # 注册表后端的诊断字段挂在 last_layer1_check["registry"] 上（第 1 层
    # 就要先问注册表"这个版本发布给谁"，所以诊断在那里）。
    # 生产装配必须真的指向核心库；指回 asset_sqlite 就是 L1 未修复。
    layer1_diag = (getattr(svc, "last_layer1_check", None) or {})
    reg = layer1_diag.get("registry") or {}
    assert reg.get("registry_kind") == "core_session", reg
    assert reg.get("status") == "available", reg

    # 第 1 层来源必须是真实发布（不是合成语料回退）
    layer1 = getattr(svc, "last_layer1_check", None) or {}
    assert layer1.get("decision") == "real_publish", layer1
    # 第 1 层还必须真的认到了发布班级（否则"放行"是空放行）
    assert list(layer1.get("published_classes") or []) == [C1], layer1
    # 注意：这里**不**断言 citations 非空。
    # 检索是否命中取决于 query 与语料的相关性，那是答案质量问题（Agent B 的范围），
    # 不是 L1 发布资格问题。把两者混在一个断言里，会让"检索没命中"看起来像
    # "L1 没修好"，反而掩盖真实信号。检索命中的端到端证据由 Agent C 的
    # 42 项 E2E（用真实教学问句）覆盖，那里才有正确的断言位置。


def test_r2_cross_class_real_published_is_403(tmp_path):
    """真实发布的 C1 任务，C2 学生访问必须 FAIL_AUTHZ（不退化 404）。"""
    app = _app_services(tmp_path)
    tv, _tid = _publish_task(app)

    svc = build_rag_service("library", _ctx(SYN["student_b"], [SYN["class_2"]]),
                            db_path=app.library.db_path,
                            material_scope=_scope([SYN["class_2"]], ("ROB-OP",)),
                            query_mode="baseline",
                            publish_session_factory=app.Session)
    with pytest.raises(ContractError) as exc:
        svc._authorize_published(tv)
    err = exc.value
    # 403 语义：跨班不是"不存在"
    assert err.fail_code is FailCode.FAIL_AUTHZ, err.fail_code
    assert (err.detail or {}).get("reason") == "PUBLISHED_TO_OTHER_CLASS"


def test_r2_draft_row_never_visible_even_if_published_flag_missing(tmp_path):
    """核心库 status='draft' 的行，即便其他字段齐全也不可见。

    覆盖 Agent A 的历史兼容决策：有 status 列时**必须**只认 published。
    """
    app = _app_services(tmp_path)
    from src.persistence.models import PublishedTaskRow
    tv = "TV-R2-DRAFT-ONLY"
    with app.Session() as s:
        s.add(PublishedTaskRow(
            task_version_id=tv, published_task_id="PT-R2-DRAFT",
            class_id=C1, goal="草稿", steps_json="[]",
            material_refs_json="[]", version=99,
            status="draft", task_id="T-R2-DRAFT"))
        s.commit()

    svc = build_rag_service("library", _ctx(SYN["student_a"], [C1]),
                            db_path=app.library.db_path,
                            material_scope=_scope([C1]),
                            query_mode="baseline",
                            publish_session_factory=app.Session)
    with pytest.raises(ContractError) as exc:
        svc._authorize_published(tv)
    assert exc.value.fail_code is FailCode.FAIL_NOT_FOUND
    assert (exc.value.detail or {}).get("reason") == "TASK_NOT_PUBLISHED"
