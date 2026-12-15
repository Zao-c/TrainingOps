# -*- coding: utf-8 -*-
"""TO-02 / ARC-01 + PERF-01：可选问数模块故障隔离，以及 /healthz vs /readyz 分层。

这组测试锁死两件在改造前会真实出错的事：

  1. 运营汇总、管理授权、受控问数原本塞在**同一个** try 块里。问数构造期
     抛异常会连带把运营汇总与管理授权一起清空 —— 一个可选模块的故障，
     代价是整块运营面变 404，而健康检查照旧报 200。
  2. 唯一的健康接口不碰数据库。核心库真的挂了，首页 500，健康检查全绿，
     编排器因此继续把流量送进来。

断言全部走**真实 HTTP 语义**（app.dispatch 的三元组 / 真起 ThreadingHTTPServer
再经 urllib 访问），不用 mock 顶替装配逻辑，否则测的就不是装配本身。
"""
from __future__ import annotations

import json
import os
import sys
import threading

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api import app as app_module
from src.api.app import V2Application, make_server
from src.persistence.seed import SYN

ADMIN = {"X-Session-Token": "demo-admin-1"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}


def _build(tmp_path, **kwargs):
    """构造一个真实的 V2Application（SQLite 核心库 + 业务库 + 检查点库）。"""
    return V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                         str(tmp_path / "trace.jsonl"), rag_source="none", **kwargs)


def _call(app, method, path, headers=None, body=None):
    """直接走装配层的 dispatch，拿到 (status, payload)。"""
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    status, _, payload = app.dispatch(method, path, headers or {}, raw)
    return status, json.loads(payload)


def _serve(app):
    """起真实 loopback HTTP 服务，供探针脚本端到端验证用。"""
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return "http://127.0.0.1:" + str(srv.server_address[1]), srv, th


@pytest.mark.parametrize("mode", ["real", "demo"])
def test_missing_required_auth_dependency_prevents_startup(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("V2_AUTH_MODE", mode)
    monkeypatch.delenv("V2_ENV", raising=False)
    monkeypatch.setitem(sys.modules, "src.auth.service", None)

    with pytest.raises(ImportError):
        _build(tmp_path)
    assert not (tmp_path / "core.db").exists()


# =====================================================================
# AC1：问数构造异常时，运营汇总与管理授权仍然 200，问数明确 503
# =====================================================================
def test_chatbi_constructor_failure_does_not_disable_ops_or_admin(tmp_path, monkeypatch):
    """注入 OpsChatBIHandlers 构造异常 —— 运营汇总与管理授权必须继续工作。

    这是本轮的核心回归：改造前同一个 except 会把 teacher_ops 也清成 None，
    于是 /api/teacher/ops/summary 与 /api/admin/grants 一起变成 404。
    """
    import src.api.ops_chatbi_routes as chatbi_routes

    class ExplodingChatBI(object):
        def __init__(self, *args, **kwargs):
            raise RuntimeError("chatbi subsystem exploded during assembly")

    monkeypatch.setattr(chatbi_routes, "OpsChatBIHandlers", ExplodingChatBI)
    app = _build(tmp_path)

    # 组件状态可定位：只有问数降级，其余两个正常。
    assert app.component_status == {"ops": "ok", "admin": "ok", "chatbi": "degraded"}
    # 脱敏：只记异常类型名，绝不把 message（可能含路径/DSN）放进对外响应。
    assert app.component_errors["chatbi"] == "RuntimeError"
    assert "exploded" not in json.dumps(_call(app, "GET", "/readyz")[1],
                                        ensure_ascii=False)

    # 运营汇总照常 200。
    status, summary = _call(app, "GET", "/api/teacher/ops/summary?class_id=C1-SYN", ADMIN)
    assert status == 200
    assert summary["ok"] is not False

    # 管理授权照常 200（admin 身份）。
    status, grants = _call(app, "GET", "/api/admin/grants", ADMIN)
    assert status == 200
    assert "courses" in grants and "materials" in grants

    # 问数明确 503 降级，而不是 404（"路由不存在"会误导客户端）。
    status, payload = _call(app, "GET", "/api/teacher/ops/ask?q=how%20many", ADMIN)
    assert status == 503
    assert payload["degraded"] is True
    assert payload["component"] == "chatbi"
    assert payload["ok"] is False


def test_admin_failure_is_isolated_from_ops_and_chatbi(tmp_path, monkeypatch):
    """反向隔离：管理授权装配失败，不能连带关掉运营汇总与问数。"""
    import src.api.app as app_module_local

    class ExplodingManagement(object):
        def __init__(self, *args, **kwargs):
            raise RuntimeError("management assembly failed")

    monkeypatch.setattr(app_module_local, "ManagementHandlers", ExplodingManagement)
    app = _build(tmp_path)

    assert app.component_status["ops"] == "ok"
    assert app.component_status["admin"] == "degraded"
    assert app.component_status["chatbi"] == "ok"

    assert _call(app, "GET", "/api/teacher/ops/summary?class_id=C1-SYN", ADMIN)[0] == 200
    # 问数仍可用（真实问数逻辑照常应答，200）。
    assert _call(app, "GET", "/api/teacher/ops/ask?q=%E8%AE%BE%E5%A4%87", ADMIN)[0] == 200
    status, payload = _call(app, "GET", "/api/admin/grants", ADMIN)
    assert status == 503 and payload["component"] == "admin"


def test_ops_failure_degrades_admin_and_chatbi_without_crashing_app(tmp_path, monkeypatch):
    """运营统计服务装配失败：管理/问数降级为 503，但应用本身仍能起来。"""
    import src.api.ops_dashboard_routes as ops_routes

    class ExplodingOps(object):
        def __init__(self, *args, **kwargs):
            raise RuntimeError("ops dashboard assembly failed")

    monkeypatch.setattr(ops_routes, "OpsDashboardHandlers", ExplodingOps)
    app = _build(tmp_path)

    assert app.component_status["ops"] == "degraded"
    assert app.component_status["admin"] == "degraded"
    assert app.component_status["chatbi"] == "degraded"
    # 不相关的既有路由完全不受影响。
    assert _call(app, "GET", "/api/health")[0] == 200
    assert _call(app, "GET", "/healthz")[0] == 200


# =====================================================================
# AC2：/readyz 正常 200；核心库/业务库异常 503；恢复后自动转 200
# =====================================================================
def test_readyz_is_200_on_healthy_empty_authorization_tables(tmp_path):
    """空表必须视为**就绪**：零行不是故障，只是这块数据还没产生。

    这正是"查存在性而不是查行数"的原因 —— 如果就绪探测顺手做了
    `select count(*) > 0` 之类的判定，一个刚建好、还没人审核过的部署
    会被永远判为未就绪。
    """
    from sqlalchemy import text

    app = _build(tmp_path)
    status, report = _call(app, "GET", "/readyz")
    assert status == 200
    assert report["ok"] is True and report["ready"] is True
    assert report["checks"]["core_db"]["ok"] is True
    assert report["checks"]["business_db"]["ok"] is True
    # 关键表都存在（存在性检查，不查行数）。
    assert report["checks"]["core_db"]["missing_tables"] == []
    assert report["checks"]["business_db"]["missing_tables"] == []

    # 确认"零行 + 就绪"这个组合确实被覆盖到了：种子数据里这几张表是空的，
    # 而 /readyz 依然 200。
    empty_tables = ("task_review_records", "teacher_decisions", "difficulty_records")
    with app.Session() as session:
        for name in empty_tables:
            assert session.execute(text("select count(*) from " + name)).scalar() == 0
    assert _call(app, "GET", "/readyz")[0] == 200


def _inject_operational_error(engine, should_fail):
    """用 before_cursor_execute 注入 OperationalError（模拟库挂掉）。

    should_fail 是可变容器，测试里翻转它即可模拟"故障发生 -> 恢复"。
    """
    def _hook(conn, cursor, statement, parameters, context, executemany):
        if should_fail["on"]:
            raise OperationalError("SELECT 1", {}, Exception("database is gone"))

    event.listen(engine, "before_cursor_execute", _hook)
    return _hook


def test_readyz_returns_503_when_core_db_query_fails_then_recovers(tmp_path):
    """核心库查询异常 -> 503；撤销故障后**下一轮**自动转 200。"""
    app = _build(tmp_path)
    assert _call(app, "GET", "/readyz")[0] == 200

    should_fail = {"on": True}
    hook = _inject_operational_error(app.engine, should_fail)
    try:
        status, report = _call(app, "GET", "/readyz")
        assert status == 503
        assert report["ok"] is False
        assert report["checks"]["core_db"]["ok"] is False
        # 脱敏：异常类型名可以出，完整连接串/密码绝不可以。
        assert report["checks"]["core_db"]["error"] == "OperationalError"
        blob = json.dumps(report, ensure_ascii=False)
        assert "password" not in blob.lower()
        assert "sqlite:///" not in blob and "postgresql://" not in blob
        assert str(tmp_path) not in blob

        # 故障仍在：/healthz 依旧 200（进程活着），这就是分层的目的。
        assert _call(app, "GET", "/healthz")[0] == 200

        # 撤销故障 -> 下一轮就绪探测自动恢复 200。
        should_fail["on"] = False
        status, report = _call(app, "GET", "/readyz")
        assert status == 200 and report["ok"] is True
    finally:
        event.remove(app.engine, "before_cursor_execute", hook)


def test_readyz_returns_503_when_business_db_query_fails(tmp_path):
    """业务库查询异常同样必须 503（运营数据在业务库，不能只看核心库）。"""
    app = _build(tmp_path)
    should_fail = {"on": True}
    hook = _inject_operational_error(app.extended.bus_engine, should_fail)
    try:
        status, report = _call(app, "GET", "/readyz")
        assert status == 503
        assert report["checks"]["business_db"]["ok"] is False
        assert report["checks"]["core_db"]["ok"] is True

        should_fail["on"] = False
        assert _call(app, "GET", "/readyz")[0] == 200
    finally:
        event.remove(app.extended.bus_engine, "before_cursor_execute", hook)


def test_readyz_503_when_required_component_is_degraded(tmp_path, monkeypatch):
    """必需组件（运营统计）降级时，就绪必须失败；可选组件降级不参与判定。"""
    import src.api.ops_dashboard_routes as ops_routes

    class ExplodingOps(object):
        def __init__(self, *args, **kwargs):
            raise RuntimeError("ops dashboard assembly failed")

    monkeypatch.setattr(ops_routes, "OpsDashboardHandlers", ExplodingOps)
    app = _build(tmp_path)
    status, report = _call(app, "GET", "/readyz")
    assert status == 503
    assert report["components"]["ops"] == "degraded"
    assert report["required_components"] == ["ops"]
    # 可选组件降级不影响就绪：admin/chatbi 在 optional 列表里。
    assert set(report["optional_components"]) == {"admin", "chatbi"}


def test_optional_component_degradation_keeps_readyz_200(tmp_path, monkeypatch):
    """问数降级属于局部功能不可用，不该把整个实例摘出流量。"""
    import src.api.ops_chatbi_routes as chatbi_routes

    class ExplodingChatBI(object):
        def __init__(self, *args, **kwargs):
            raise RuntimeError("chatbi assembly failed")

    monkeypatch.setattr(chatbi_routes, "OpsChatBIHandlers", ExplodingChatBI)
    app = _build(tmp_path)
    status, report = _call(app, "GET", "/readyz")
    assert status == 200
    assert report["components"]["chatbi"] == "degraded"


def test_api_ready_alias_matches_readyz(tmp_path):
    """兼容别名 /api/ready 与 /readyz 语义完全一致。"""
    app = _build(tmp_path)
    assert _call(app, "GET", "/readyz")[0] == _call(app, "GET", "/api/ready")[0] == 200


# =====================================================================
# 向后兼容：既有存活接口行为不变
# =====================================================================
def test_existing_health_endpoints_stay_backward_compatible(tmp_path):
    """/api/health 与 /healthz 都必须继续 200，且 /api/health 字段不退化。"""
    app = _build(tmp_path)
    status, health = _call(app, "GET", "/api/health")
    assert status == 200
    # 既有客户端依赖的键一个都不能少。
    for key in ("ok", "service", "db", "checkpointer", "persistence",
                "router", "router_mode", "router_is_local_substitute",
                "model_role", "rag_source", "vision", "auth"):
        assert key in health
    assert health["ok"] is True
    assert health["router_mode"] == "local_substitute"
    # 关键向后兼容约束：/api/health 的响应体是逐字节金标，
    # 组件状态**不得**作为新字段塞进来（那会打红 R22C5 的 85 场景比对）。
    assert "components" not in health
    # 组件状态改由新增的 /readyz 承载，信息不丢失、位置不越界。
    assert _call(app, "GET", "/readyz")[1]["components"]["ops"] == "ok"
    assert _call(app, "GET", "/healthz")[0] == 200


def test_liveness_does_not_touch_the_database(tmp_path):
    """存活探针必须与数据库完全解耦：库挂了它仍然 200。"""
    app = _build(tmp_path)
    should_fail = {"on": True}
    hook = _inject_operational_error(app.engine, should_fail)
    hook_biz = _inject_operational_error(app.extended.bus_engine, should_fail)
    try:
        status, payload = _call(app, "GET", "/healthz")
        assert status == 200 and payload["alive"] is True
        assert payload["probe"] == "liveness"
        # 同一时刻就绪探针必须 503 —— 这正是"分层"的意义。
        assert _call(app, "GET", "/readyz")[0] == 503
    finally:
        event.remove(app.engine, "before_cursor_execute", hook)
        event.remove(app.extended.bus_engine, "before_cursor_execute", hook_biz)


# =====================================================================
# d05_deploy_log.py：消费 /readyz，503 时退出码非零
# =====================================================================
def test_deploy_log_probe_uses_readyz_and_exits_nonzero_on_503(tmp_path):
    """探针默认走 /readyz；实例不就绪时退出码必须非零。"""
    from scripts import d05_deploy_log as OPS

    app = _build(tmp_path)
    base, srv, th = _serve(app)
    try:
        # 默认路径就是 /readyz（不是旧的 /api/health）。
        assert OPS.DEFAULT_READINESS_PATH == "/readyz"
        healthy = OPS.probe(base)
        assert healthy["path"] == "/readyz"
        assert healthy["ok"] is True and healthy["http_status"] == 200

        summary = OPS.monitoring_summary(base)
        assert summary["health_ok"] is True
        assert summary["probe_path"] == "/readyz"
        assert summary["components"]["ops"] == "ok"

        # 注入故障 -> 探针必须拿到 503 且报告不就绪（调用方据此 exit 1）。
        should_fail = {"on": True}
        hook = _inject_operational_error(app.engine, should_fail)
        try:
            broken = OPS.probe(base)
            assert broken["ok"] is False
            assert broken["http_status"] == 503
            # 503 的响应体要能读出是哪个依赖没就绪。
            assert broken["body"]["checks"]["core_db"]["ok"] is False
        finally:
            event.remove(app.engine, "before_cursor_execute", hook)

        # 恢复后自动转回 ok。
        assert OPS.probe(base)["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


def test_deploy_log_main_returns_nonzero_exit_code_on_unready(tmp_path, monkeypatch):
    """端到端：__main__ 的退出码契约 —— 503 时 sys.exit(1)，就绪时 sys.exit(0)。"""
    import runpy

    from scripts import d05_deploy_log as OPS

    app = _build(tmp_path)
    base, srv, th = _serve(app)
    try:
        # 就绪：退出码 0。
        monkeypatch.setattr(sys, "argv", ["d05_deploy_log.py", base])
        with pytest.raises(SystemExit) as ok_exit:
            runpy.run_path(OPS.__file__, run_name="__main__")
        assert ok_exit.value.code == 0

        # 未就绪：退出码非零。
        should_fail = {"on": True}
        hook = _inject_operational_error(app.engine, should_fail)
        try:
            monkeypatch.setattr(sys, "argv", ["d05_deploy_log.py", base])
            with pytest.raises(SystemExit) as bad_exit:
                runpy.run_path(OPS.__file__, run_name="__main__")
            assert bad_exit.value.code != 0
        finally:
            event.remove(app.engine, "before_cursor_execute", hook)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


def test_deploy_log_accepts_custom_readiness_path(tmp_path):
    """--readiness-path 可切回 /api/health（保留旧部署方式的退路）。"""
    from scripts import d05_deploy_log as OPS

    base, path = OPS._parse_args(["http://127.0.0.1:9999", "--readiness-path", "/api/health"])
    assert base == "http://127.0.0.1:9999"
    assert path == "/api/health"

    base2, path2 = OPS._parse_args(["--readiness-path=/healthz"])
    assert base2 == "http://127.0.0.1:8765"
    assert path2 == "/healthz"


def test_degraded_component_never_leaks_secret_material(tmp_path, monkeypatch):
    """降级占位返回体不得包含任何敏感材料或本机路径。"""
    import src.api.ops_chatbi_routes as chatbi_routes

    class ExplodingChatBI(object):
        def __init__(self, *args, **kwargs):
            raise RuntimeError("boom at /secret/path/credential.json")

    monkeypatch.setattr(chatbi_routes, "OpsChatBIHandlers", ExplodingChatBI)
    app = _build(tmp_path)
    status, payload = _call(app, "GET", "/api/teacher/ops/ask?q=x", ADMIN)
    assert status == 503
    blob = json.dumps(payload, ensure_ascii=False)
    assert "secret" not in blob
    assert str(tmp_path) not in blob
    # 就绪响应同样不得回显 message。
    ready_blob = json.dumps(_call(app, "GET", "/readyz")[1], ensure_ascii=False)
    assert "boom" not in ready_blob
    assert "secret" not in ready_blob
    assert str(tmp_path) not in ready_blob
