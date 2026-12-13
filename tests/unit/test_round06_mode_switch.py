# -*- coding: utf-8 -*-
"""RAG-RETRIEVAL-ROUTING-06：三模式开关与一键回退（Lead）。

契约（docs/specs/rag-round06-contract.md）：
  * rag_query_mode ∈ {baseline, improved, multipath}，默认 baseline；
  * 服务端配置（构造参数 > V2_RAG_QUERY_MODE），绝不读 HTTP 请求体；
  * 未知值 fail closed；不做 strip/lower 静默容错；
  * 一键回退 = 改回 baseline，chunk 序列与「从未启用候选」一致。
"""
from __future__ import annotations

import pytest

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError
from src.rag.library_service import (
    DEFAULT_QUERY_MODE, ENV_QUERY_MODE, VALID_QUERY_MODES, resolve_query_mode,
)


def test_default_is_baseline():
    assert DEFAULT_QUERY_MODE == "baseline"
    assert resolve_query_mode(None, env={}) == "baseline"


def test_all_three_modes_are_recognised():
    """三模式必须都被接受（multipath 为本轮新增候选）。"""
    for mode in ("baseline", "improved", "multipath"):
        assert resolve_query_mode(mode, env={}) == mode
    assert "multipath" in VALID_QUERY_MODES


def test_explicit_wins_over_env():
    assert resolve_query_mode("multipath", env={ENV_QUERY_MODE: "baseline"}) == "multipath"


@pytest.mark.parametrize("bad", ["bogus", "", "multipath ", "MULTIPATH", "candidate", 42])
def test_unknown_mode_fails_closed(bad):
    with pytest.raises(ContractError) as ei:
        resolve_query_mode(bad, env={})
    assert ei.value.fail_code == FailCode.FAIL_SCHEMA


def test_env_unknown_fails_closed():
    with pytest.raises(ContractError):
        resolve_query_mode(None, env={ENV_QUERY_MODE: "nope"})


def test_request_body_cannot_switch_mode():
    """请求体没有切换模式的入口（静态断言）。"""
    import inspect
    from src.api import app as app_mod
    src = inspect.getsource(app_mod)
    assert 'body.get("rag_query_mode")' not in src
    assert "body['rag_query_mode']" not in src


def test_rollback_to_baseline_restores_default():
    assert resolve_query_mode("multipath", env={}) == "multipath"
    assert resolve_query_mode("baseline", env={}) == "baseline"
    assert resolve_query_mode(None, env={}) == "baseline"
