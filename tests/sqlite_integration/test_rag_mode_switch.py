# -*- coding: utf-8 -*-
"""RAG-QUALITY-GATE-05：检索查询模式开关与一键回退测试。

契约（docs/specs/rag-gray-release-contract.md）：
  * rag_query_mode 是**服务端配置**，取值 baseline / improved，默认 baseline；
  * 未知取值 fail closed（ContractError FAIL_SCHEMA），不猜测、不静默回退；
  * 绝不接受 HTTP 请求体控制；
  * 回退 = 改回 baseline（或删环境变量），行为与"从未启用候选"一致；
  * 不改 AgentState / FailCode / 图节点 / 人工确认 / Checkpoint。
"""
from __future__ import annotations

import os

import pytest

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError
from src.rag.library_service import (
    DEFAULT_QUERY_MODE,
    ENV_QUERY_MODE,
    VALID_QUERY_MODES,
    resolve_query_mode,
)


def test_default_mode_is_baseline():
    """未配置时必须是 baseline —— 候选模式绝不能成为默认。

    模式集合会随迭代增加（GATE-05 加 improved、ROUTING-06 加 multipath），
    因此断言「baseline 合法 + 默认必须是 baseline」，而不是把集合写死。
    """
    assert DEFAULT_QUERY_MODE == "baseline"
    assert "baseline" in VALID_QUERY_MODES
    assert "improved" in VALID_QUERY_MODES
    assert "multipath" in VALID_QUERY_MODES
    assert resolve_query_mode(None, env={}) == "baseline"
    assert resolve_query_mode(None, env={}) == "baseline"


def test_explicit_mode_wins_over_env():
    assert resolve_query_mode("improved", env={ENV_QUERY_MODE: "baseline"}) == "improved"
    assert resolve_query_mode("baseline", env={ENV_QUERY_MODE: "improved"}) == "baseline"


def test_env_mode_is_honoured_when_not_explicit():
    assert resolve_query_mode(None, env={ENV_QUERY_MODE: "improved"}) == "improved"
    assert resolve_query_mode(None, env={ENV_QUERY_MODE: "baseline"}) == "baseline"


def test_env_uppercase_is_a_config_error_not_silent_normalisation():
    """大小写不一致属于配置错误：静默 lower() 会让运维误判启用了候选。"""
    with pytest.raises(ContractError):
        resolve_query_mode(None, env={ENV_QUERY_MODE: "BASELINE"})


@pytest.mark.parametrize("bad", ["bogus", "", "candidate_2", "improved ", 123, "IMPROVED_V2"])
def test_unknown_mode_fails_closed(bad):
    """未知取值必须失败关闭，包括空串与带空格的拼写错误（不得静默容错）。"""
    with pytest.raises(ContractError) as ei:
        resolve_query_mode(bad, env={})
    assert ei.value.fail_code == FailCode.FAIL_SCHEMA
    assert "baseline" in ei.value.message and "improved" in ei.value.message


def test_env_unknown_mode_fails_closed():
    with pytest.raises(ContractError) as ei:
        resolve_query_mode(None, env={ENV_QUERY_MODE: "bogus"})
    assert ei.value.fail_code == FailCode.FAIL_SCHEMA


def test_service_records_mode_in_observation(monkeypatch):
    """服务实例必须如实报告本次使用的模式（纯观测，不参与放行）。"""
    from src.rag.library_service import RealLibraryRAGService
    from src.contracts.identity import TrustedContext
    from src.authz import MaterialScope

    ctx = TrustedContext.from_session("u-1", "student", "TENANT-SYN", ["C1-SYN"],
                                      "TRC", "REQ")
    scope = MaterialScope(course_codes=("ELEC",))
    db = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "assets", "real", "library.db")
    if not os.path.exists(db):
        pytest.skip("real library db not available in this checkout")
    for mode in ("baseline", "improved"):
        svc = RealLibraryRAGService(ctx, db_path=db, material_scope=scope,
                                    query_mode=mode)
        assert svc.query_mode == mode
        assert svc._query_fn is not None


def test_rollback_to_baseline_is_available_without_code_change():
    """一键回退：改回 baseline 即恢复原行为，无需删代码/改结构。"""
    # 默认（不配置）= baseline，这就是回退状态本身。
    assert resolve_query_mode(None, env={}) == "baseline"
    # 候选 -> 回退
    assert resolve_query_mode("improved", env={}) == "improved"
    assert resolve_query_mode("baseline", env={}) == "baseline"


def test_api_rejects_request_body_attempt_to_switch_mode():
    """请求体不能控制查询模式：构造参数/环境变量之外没有入口。

    这里做静态断言：V2Application 从 body 读取的键不含 rag_query_mode。
    """
    import inspect
    from src.api import app as app_mod

    src = inspect.getsource(app_mod)
    # 允许在构造参数与 health 观测里出现，但不得从 body 取
    assert 'body.get("rag_query_mode")' not in src
    assert "body['rag_query_mode']" not in src
