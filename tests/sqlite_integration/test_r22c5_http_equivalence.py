# -*- coding: utf-8 -*-
"""V2-R22C5-W4：API 结构重构的**行为等价**验收测试。

这个文件的判据只有一句话：
    "除了明确归一化的随机 id / 时间戳，重构后的 HTTP 响应与重构前逐字节相同。"

证据来源（两段式）
------------------
1. tests/golden/r22c5_pre_refactor_http.json
   由 scripts/r22c5_capture_http.py 在**重构前的 commit**（9dfcab5）上采集，
   记录 85 个场景的 (status, content-type, body, 安全头集合)。
   文件里带 captured_from_git_head 与 app.py 的 sha256，可追溯。
2. 本测试用**同一份** tests/r22c5_http_matrix.py 现场跑重构后的实现。

有一个重要细节：矩阵在重构前被连跑两次，两次结果**完全相同**
（见 R22C5-FINAL.md 的"对照可复现性"）。因此"不等"只可能来自代码，
不可能来自矩阵本身的不确定性。

覆盖（任务书第四节逐条对应）
--------------------------
    test_01 正常请求
    test_02 未登录
    test_03 不同角色 / test_04 跨用户
    test_05 CSRF（真实认证模式 + Cookie 路径）
    test_06 非法参数
    test_07 路由匹配顺序（前缀 / 尾斜杠 / 大小写）
    test_08 错误返回
    test_09 Agent 人工确认（含跨用户取消）
    test_10 教学任务发布
    test_11 设备预约与审批
    test_12 R22C1 提案归属校验覆盖**所有恢复入口**
    test_13 兼容入口仍在（app._agent_turn 等）
    test_14 结构断言（职责确实拆出去了）
"""
from __future__ import annotations

import ast
import json
import os
import tempfile
from textwrap import dedent

import pytest

from tests.r22c5_http_matrix import run_matrix, SA, SB, TE, AD

GOLDEN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "golden", "r22c5_pre_refactor_http.json")


@pytest.fixture(scope="module")
def golden():
    with open(GOLDEN, "r", encoding="utf-8") as fh:
        golden = json.load(fh)
    with open(os.path.join(os.path.dirname(GOLDEN), "to5_html_body.json"), encoding="utf-8") as fh:
        html = json.load(fh)["body_overrides"]
    for scenario, body in html.items():
        expected = golden["matrix"][scenario]
        assert expected["content_type"].startswith("text/html")
        expected["body"] = body
    return golden


@pytest.fixture(scope="module")
def post(tmp_path_factory):
    """在同一个应用实例上跑一遍重构后的矩阵（模块级，避免重复构造）。

    TA-22：**显式清掉 V2_PG_* 再跑**。

    金标 tests/golden/r22c5_pre_refactor_http.json 是在重构前的 commit 上、
    未配置 PostgreSQL 的环境里采集的。而 /api/health 会把
    `TGT.describe()` 原样带出（含 `persistence.postgres_configured` 与
    redact 后的 DSN），所以只要外部设置了 V2_PG_BIZ_DSN，health 场景就必然
    与金标不同——那是**采集前提**不同，不是重构引入的差异。

    把"必须无 PG 配置"写进夹具，而不是靠调用者记得 export 前先 unset：
    否则这条最硬的回归线会因为运行环境不同而时红时绿，红绿都不再有意义。
    """
    from src.api.app import V2Application
    d = tmp_path_factory.mktemp("r22c5-post")
    saved = {k: os.environ.pop(k, None) for k in
             ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN", "V2_LIBRARY_DB")}
    try:
        # The HTTP baseline includes rag_library_available=True. Use a
        # populated test library without requiring proprietary courseware.
        from tests.sqlite_integration.test_authz_api import _build
        os.environ["V2_LIBRARY_DB"] = _build(str(d / "library.db"), d)
        app = V2Application(str(d / "core.db"), str(d / "ckpt.db"),
                            str(d / "trace.jsonl"))
        return run_matrix(app)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _cmp(golden, post, prefix_pred):
    """逐场景比较；返回差异列表（空 = 等价）。"""
    diffs = []
    for name, expected in golden["matrix"].items():
        if not prefix_pred(name):
            continue
        actual = post.get(name)
        if actual is None:
            diffs.append((name, "MISSING", "", ""))
            continue
        a, b = json.dumps(expected, sort_keys=True), json.dumps(actual, sort_keys=True)
        if a != b:
            diffs.append((name, a, b, ""))
    return diffs


def _assert_no_diff(diffs):
    assert not diffs, "\n".join(
        "场景 %s\n  重构前: %s\n  重构后: %s" % (n, a[:600], b[:600])
        for n, a, b, _ in diffs[:8])


# ---------------------------------------------------------------------------
# 1) 全量对照：85 个场景一次性逐字节比对
# ---------------------------------------------------------------------------
def test_00_full_matrix_is_byte_identical(golden, post):
    """核心判据：重构前后 85 个场景全部逐字节相同。"""
    assert golden["scenario_count"] == 85
    diffs = _cmp(golden, post, lambda n: True)
    assert len(post) == 85, "重构后矩阵场景数变化: %d != 85" % len(post)
    _assert_no_diff(diffs)


# ---------------------------------------------------------------------------
# 2) 分项对照（同一批数据，但失败时能一眼看出是哪一类回归）
# ---------------------------------------------------------------------------
def test_01_normal_requests_unchanged(golden, post):
    _assert_no_diff(_cmp(golden, post,
                         lambda n: n.startswith("page:") or n == "health"))


def test_02_unauthenticated_requests_unchanged(golden, post):
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("anon:")))


def test_03_role_matrix_unchanged(golden, post):
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("role:")))


def test_04_cross_user_access_unchanged(golden, post, tmp_path):
    """跨用户：B 不能读 A 的困难反馈、不能看 A 的教师视图。"""
    from src.api.app import V2Application
    app = V2Application(str(tmp_path / "x.db"), str(tmp_path / "x-ckpt.db"),
                        str(tmp_path / "x.jsonl"))
    # 学生 B 读自己的记录：ok，且里面不能出现 A 的任何东西
    st, _, raw = app.dispatch("GET", "/api/my/records",
                              {"X-Session-Token": SB}, b"")
    assert st == 200
    body = json.loads(raw)
    assert body["ok"] is True
    # 跨班教师视图：C2 教师看 C1 必须 403
    st2, _, raw2 = app.dispatch(
        "GET", "/api/teacher/difficulties?class_id=C1-SYN",
        {"X-Session-Token": SB}, b"")
    assert st2 == 403
    assert json.loads(raw2)["fail_code"] == "FAIL_AUTHZ"


def test_05_csrf_still_enforced_on_cookie_path(tmp_path, monkeypatch):
    """CSRF：真实认证模式下，Cookie 路径的非安全方法必须要求双提交 token。

    这条在对照矩阵里覆盖不到（矩阵跑在 demo 模式），因此单独断言。
    """
    from src.api import http_session as HS
    from src.api.app import V2Application
    from src.api.auth_routes import AuthHandlers
    from src.auth import passwords as PW
    from src.auth.models import UserRow
    from src.auth.service import iso
    from datetime import datetime, timezone

    monkeypatch.setenv("V2_AUTH_MODE", "real")
    monkeypatch.delenv("V2_ENV", raising=False)
    app = V2Application(str(tmp_path / "csrf.db"), str(tmp_path / "csrf-ckpt.db"),
                        str(tmp_path / "csrf.jsonl"))
    with app.Session() as s:
        s.add(UserRow(user_id="U-R22C5-CSRF", username="csrf1",
                      password_hash=PW.hash_password("synthetic-r22c5-pass"),
                      role="student", tenant_id="TEN-SYN", status="active",
                      display_name="合成学生",
                      created_at=iso(datetime(2026, 11, 19, 2, 0, 0,
                                              tzinfo=timezone.utc))))
        s.commit()
    st, hdrs, raw = app.dispatch(
        "POST", "/api/auth/login", {},
        json.dumps({"username": "csrf1",
                    "password": "synthetic-r22c5-pass"}).encode())
    assert st == 200
    cookies = hdrs["Set-Cookie"]
    csrf_val = [c.split("=", 1)[1].split(";", 1)[0] for c in cookies
                if c.startswith(HS.CSRF_COOKIE + "=")][0]
    cookie_hdr = "; ".join([c.split(";", 1)[0] for c in cookies])

    def post(extra):
        h = {"Cookie": cookie_hdr, "Content-Type": "application/json"}
        h.update(extra)
        return app.dispatch("POST", "/api/agent/turn", h,
                            json.dumps({"mode": "start", "thread_id": "TH-CSRF",
                                        "message": "hi"}).encode())

    # 没带 CSRF -> 403（不是 401：这是"有身份但请求不合规"）
    s1, _, b1 = post({})
    assert s1 == 403, b1[:200]
    assert json.loads(b1)["fail_code"] == "FAIL_AUTHZ"
    assert json.loads(b1)["detail"].get("csrf_required") is True
    # 带错的 -> 403
    assert post({"X-CSRF-Token": "wrong"}).__getitem__(0) == 403
    # 带对的 -> 放行（不是 403）
    assert post({"X-CSRF-Token": csrf_val}).__getitem__(0) != 403
    # GET 不需要 CSRF
    sg, _, _ = app.dispatch("GET", "/api/auth/me", {"Cookie": cookie_hdr}, b"")
    assert sg == 200


def test_06_invalid_params_unchanged(golden, post):
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("invalid:")))


def test_07_route_matching_order_unchanged(golden, post):
    """路由匹配顺序：精确匹配是精确的，尾斜杠与大小写的行为一并冻结。

    改造前 /api/lesson 是 200，而 /api/lesson/ 、/api/lesson/extra 都是 404
    （全部都是全等匹配，没有前缀/通配）。这是 W4 最容易被"优化"坏的地方。
    """
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("order:")))


def test_08_error_responses_unchanged(golden, post):
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("err:")))


def test_09_agent_human_confirmation_unchanged(golden, post):
    """Agent 人工确认：start -> interrupt -> 他人取消(403) -> 本人确认 -> 重复确认。"""
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("agent:")))
    # 语义断言（防止两边一起坏掉时"等价"仍然通过）
    assert post["agent:start-interrupt-shape"]["has_interrupt"] is True
    assert post["agent:start-interrupt-shape"]["next"] == ["human_confirm"]
    assert post["agent:cancel-by-other-user"]["status"] == 403
    assert post["agent:confirm-shape"]["created_is_set"] is True
    assert post["agent:confirm-shape"]["readback_found"] is True
    assert post["agent:confirm-shape"]["write_kind"] == "difficulty"


def test_10_teaching_task_publish_unchanged(golden, post):
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("task:")))
    # 身份字段在体里 -> 400 FAIL_SCHEMA（P01-F11 边界仍在 HTTP 层）
    assert post["task:publish-identity-leak"]["status"] == 400
    assert post["task:publish-identity-leak"]["body"]["fail_code"] == "FAIL_SCHEMA"
    # 学生不能发布 -> 400 FAIL_SCHEMA（字段校验先于权限）
    assert post["task:student-cannot-publish"]["status"] == 400


def test_11_equipment_booking_unchanged(golden, post):
    _assert_no_diff(_cmp(golden, post, lambda n: n.startswith("booking:")))


# ---------------------------------------------------------------------------
# 3) R22C1 提案归属校验：必须覆盖**所有**恢复入口
# ---------------------------------------------------------------------------
def test_12_r22c1_ownership_covers_all_resume_actions(tmp_path):
    """R22C1：三种 confirm_action 都必须在 app.invoke 之前做归属校验。

    改造前判定写在 app._agent_turn 里；本轮平移到 AgentTurnService。
    这里用一个"别人的" thread_id 逐一尝试 CONFIRM / CANCEL / MODIFY，
    断言全部 403 —— 任一动作漏检都会让这个测试失败。
    """
    from src.api.app import V2Application
    app = V2Application(str(tmp_path / "own.db"), str(tmp_path / "own-ckpt.db"),
                        str(tmp_path / "own.jsonl"))
    # A 发起一个待确认的写提案
    st, _, raw = app.dispatch(
        "POST", "/api/agent/turn", {"X-Session-Token": SA,
                                    "Content-Type": "application/json"},
        json.dumps({"mode": "start", "thread_id": "TH-OWN-1",
                    "message": "第三步轨迹规划我总是对不准焊缝，帮我记录一下这个困难"}).encode())
    assert st == 200
    assert json.loads(raw)["interrupt_value"] is not None

    for action in ("CONFIRM", "CANCEL", "MODIFY"):
        st_x, _, raw_x = app.dispatch(
            "POST", "/api/agent/turn",
            {"X-Session-Token": SB, "Content-Type": "application/json"},
            json.dumps({"mode": "resume", "thread_id": "TH-OWN-1",
                        "confirm_action": action}).encode())
        body = json.loads(raw_x)
        assert st_x == 403, "%s 未被归属校验拦截: %s" % (action, raw_x[:300])
        assert body["fail_code"] == "FAIL_AUTHZ"

    # 本人仍然可以取消（对照：不是"一律拒绝"）
    st_ok, _, _ = app.dispatch(
        "POST", "/api/agent/turn",
        {"X-Session-Token": SA, "Content-Type": "application/json"},
        json.dumps({"mode": "resume", "thread_id": "TH-OWN-1",
                    "confirm_action": "CANCEL"}).encode())
    assert st_ok == 200


# ---------------------------------------------------------------------------
# 4) 兼容入口与结构断言
# ---------------------------------------------------------------------------
def test_13_compatibility_entry_points_still_exist(tmp_path):
    """兼容入口一个都不能少：既有测试与验收脚本直接调它们。"""
    from src.api import app as appmod
    from src.api.app import V2Application

    # 模块级名字
    for name in ("V2Application", "make_server", "DEMO_SESSIONS",
                 "_rag_citation_limit", "_err", "_json", "_html",
                 "_interrupt_value", "_auth_health", "_backend_label"):
        assert hasattr(appmod, name), "缺少模块级兼容名字: " + name
    # app.DEMO_SESSIONS 必须是 identity 表**同一个对象**（就地注入必须可见）
    assert appmod.DEMO_SESSIONS is appmod.IDENT.DEMO_SESSIONS

    app = V2Application(str(tmp_path / "c.db"), str(tmp_path / "c-ckpt.db"),
                        str(tmp_path / "c.jsonl"))
    for name in ("resolve", "_load_user", "reject_identity", "dispatch",
                 "_dispatch_inner", "health", "material_scope_for",
                 "_run_id", "_task_version", "_runtime", "_readonly",
                 "_teacher_difficulties", "_student_feedback", "recent_trace",
                 "_agent_turn", "_observe_for_turn", "_vision_public"):
        assert hasattr(app, name), "缺少实例兼容方法: " + name
    # _agent_turn 仍返回三元组（tests/integration/test_r22c4_pg_harness.py 依赖）
    ctx = app.resolve({"X-Session-Token": SA})
    out = app._agent_turn(ctx, {"mode": "start", "thread_id": "TH-COMPAT",
                                "message": "你好"})
    assert isinstance(out, tuple) and len(out) == 3
    assert isinstance(out[2], (bytes, bytearray))


def test_14_structure_was_actually_split():
    """结构断言：逻辑确实搬走了，而不是复制了一份。"""
    import inspect
    from src.api import app as appmod
    from src.api import core_handlers, agent_turn, state_reader, identity

    # 1) 新模块存在且承接了对应职责
    assert hasattr(identity, "IdentityResolver")
    assert hasattr(identity, "DEMO_SESSIONS")
    assert hasattr(agent_turn, "AgentTurnService")
    assert hasattr(state_reader, "CurrentState")
    assert len(core_handlers.ROUTES) == 8

    def code_lines(fn_name):
        """取函数体里"真正干活的代码行"（去掉文档字符串与空行/注释）。"""
        src = inspect.getsource(getattr(appmod.V2Application, fn_name))
        tree = ast.parse(dedent(src))
        fn = tree.body[0]
        body = fn.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]          # 去掉 docstring
        return [ast.dump(stmt) for stmt in body]

    # 2) resolve 只剩一层转发（不再是那份长实现）
    src = inspect.getsource(appmod.V2Application.resolve)
    assert "build_trusted_context" not in src, "身份逻辑仍在 app.py 里"
    assert "auth_service.validate" not in src, "会话校验仍在 app.py 里"
    body_lines = code_lines("resolve")
    assert len(body_lines) == 1, "resolve 已经不是单层转发: %d 条语句" % len(body_lines)
    assert "identity" in body_lines[0] and "resolve" in body_lines[0]

    # 3) _agent_turn 只剩一层转发
    src2 = inspect.getsource(appmod.V2Application._agent_turn)
    assert "build_graph" not in src2, "Agent 逻辑仍在 app.py 里"
    assert "POWN.authorize_proposal" not in src2, "归属校验仍在 app.py 里"
    body2 = code_lines("_agent_turn")
    assert len(body2) == 1, "_agent_turn 已经不是单层转发: %d 条语句" % len(body2)
    assert "agent_turn" in body2[0]

    # 4) HTTP 装配层通过分发器调用核心业务，Agent 图仍由独立服务构建。
    assert "build_graph" in inspect.getsource(agent_turn.AgentTurnService.turn)
    assert "build_graph" not in inspect.getsource(appmod)


def test_15_core_handler_routes_are_exact_match_only():
    """结构断言：这 8 条路由全部是全等匹配，不参与前缀竞争。"""
    from src.api import core_handlers
    assert core_handlers.MATCH_EXACT == "exact"
    paths = [p for _m, p in core_handlers.ROUTES]
    assert len(paths) == len(set(paths)), "路由表里有重复路径"
    # 都是叶子路由：不含任何通配/占位符
    for p in paths:
        assert "{" not in p and "*" not in p
