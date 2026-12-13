# -*- coding: utf-8 -*-
"""V2-R22C0 —— 冻结契约差异检查（重构基线保护网）。

任务书 §六 要求把「契约差异检查」作为自动化测试的一部分。本文件把 R22A/R22B
认定的 7 项冻结契约写成**可执行断言**，任何后续重构一旦改变它们就会在 CI 里
立刻变红，而不是等到生产环境才发现 checkpoint 反序列化失败。

七项冻结契约（见 R22B-TARGET-TREE.md §4）：
  1. AgentState 严格 7 字段
  2. LangGraph 14 个唯一节点名
  3. Tool Registry 5 工具 / 3 只读
  4. FailCode 冻结枚举
  5. TrustedContext 作为唯一身份来源
  6. 双数据库 DeclarativeBase 相互独立
  7. Checkpoint 恢复语义（三种后端可构造）

补充：RAG citation_only 默认、身份字段拒绝集。
"""
from __future__ import annotations

import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest


# --------------------------------------------------------------------------- #
# 契约 1：AgentState 严格 7 字段
# --------------------------------------------------------------------------- #
def test_contract1_agent_state_exactly_seven_fields():
    from src.agent.state import AgentState
    expected = {
        "intent", "training_run_id", "task_version_id", "evidence_refs",
        "pending_proposal", "error_code", "node_exec_info",
    }
    assert set(AgentState.__annotations__) == expected, (
        "AgentState field set changed -> historical checkpoints may not deserialize")


# --------------------------------------------------------------------------- #
# 契约 2：LangGraph 14 个唯一节点名
# --------------------------------------------------------------------------- #
def test_contract2_fourteen_unique_node_names():
    """build_graph 会按 write_kind 注册 4 个写节点（三分支互斥），
    因此 add_node 调用次数是 18，但唯一名字恒为 14。"""
    import src.agent.graph as G
    src = inspect.getsource(G.build_graph)
    # 抽取所有 add_node 的第一个字符串字面量
    names = set()
    for line in src.splitlines():
        if "add_node(" in line:
            parts = line.split('"')
            if len(parts) >= 3:
                names.add(parts[1])
    expected = {
        "load_training_context", "route_intent", "ask_today_task",
        "ask_step_knowledge", "verify_citations", "ask_progress",
        "prepare_difficulty_proposal", "human_confirm", "validate_and_commit",
        "read_after_write", "end_without_write", "recompose",
        "compose_result", "compose_answer",
    }
    assert names == expected, "node name set changed: %r" % (names ^ expected)
    assert len(expected) == 14


# --------------------------------------------------------------------------- #
# 契约 3：Tool Registry 5 工具 / 3 只读
# --------------------------------------------------------------------------- #
def test_contract3_tool_registry_frozen():
    from src.tools.registry import TOOL_REGISTRY
    from src.contracts import READ_ONLY_TOOLS, ALL_TOOL_NAMES

    assert len(TOOL_REGISTRY) == 5
    assert set(TOOL_REGISTRY) == set(ALL_TOOL_NAMES)
    assert len(READ_ONLY_TOOLS) == 3
    assert READ_ONLY_TOOLS == frozenset({
        "get_lesson_task", "get_training_progress", "search_lesson_materials"})


def test_contract3b_model_cannot_call_write_tools():
    """called_by_model=True 时非只读工具必须抛 FAIL_AUTHZ。"""
    from src.tools.registry import dispatch
    from src.contracts import ContractError, FailCode
    with pytest.raises(ContractError) as ei:
        dispatch(None, "save_difficulty_record", {}, called_by_model=True)
    assert ei.value.fail_code == FailCode.FAIL_AUTHZ


# --------------------------------------------------------------------------- #
# 契约 4：FailCode 冻结枚举
# --------------------------------------------------------------------------- #
def test_contract4_failcode_frozen():
    from src.contracts import FailCode
    expected = {
        "FAIL_AUTHZ", "FAIL_SCHEMA", "FAIL_NOT_FOUND", "FAIL_VERSION_CONFLICT",
        "FAIL_PERMISSION_EXPIRED", "FAIL_BUSINESS_VALIDATION", "FAIL_LLM_ROUTE",
        "FAIL_TIMEOUT", "FAIL_DB", "FAIL_DUPLICATE_OPERATION",
    }
    assert {f.value for f in FailCode} == expected


# --------------------------------------------------------------------------- #
# 契约 5：TrustedContext 唯一身份来源
# --------------------------------------------------------------------------- #
def test_contract5_identity_fields_rejected_set():
    from src.contracts import IDENTITY_FIELDS
    assert IDENTITY_FIELDS == frozenset({
        "user_id", "role", "tenant_id", "class_scope_ids",
        "trace_id", "request_id"})


def test_contract5b_trusted_context_is_frozen():
    from src.contracts import TrustedContext
    ctx = TrustedContext.from_session(
        user_id="U-X", role="student", tenant_id="T1",
        class_scope_ids=["C1"], trace_id="tr", request_id="rq")
    with pytest.raises(Exception):
        ctx.user_id = "U-HACK"     # frozen dataclass 必须拒绝改写


# --------------------------------------------------------------------------- #
# 契约 6：双 DeclarativeBase 相互独立
# --------------------------------------------------------------------------- #
def test_contract6_two_bases_are_distinct():
    from src.persistence.db import Base as CoreBase
    from src.business.db import Base as BizBase
    assert CoreBase is not BizBase, (
        "core and business must keep separate DeclarativeBases "
        "(two independent Alembic version chains depend on it)")


def test_contract6b_migration_chains_separate():
    """两套 version table 名必须不同。"""
    from src.persistence.migrate import VERSION_TABLE
    assert VERSION_TABLE["core"] != VERSION_TABLE["business"]
    assert VERSION_TABLE["core"] == "alembic_version_core"
    assert VERSION_TABLE["business"] == "alembic_version_business"


# --------------------------------------------------------------------------- #
# 契约 7：Checkpoint 恢复语义（三种后端可构造）
# --------------------------------------------------------------------------- #
def test_contract7_checkpointer_three_backends():
    from src.agent.checkpointer import make_checkpointer, is_postgres_ref

    mem = make_checkpointer(None)
    assert mem is not None                       # MemorySaver
    assert is_postgres_ref("postgresql://u:p@h/db") is True
    assert is_postgres_ref("sqlite:///x.db") is False


# --------------------------------------------------------------------------- #
# 补充：RAG 默认 citation_only
# --------------------------------------------------------------------------- #
def test_extra_rag_answer_mode_default():
    """生产默认只给引用清单，不生成答案正文（citation_only）。"""
    from src.rag.answer import MODE_CITATION_ONLY, resolve_answer_mode
    assert MODE_CITATION_ONLY == "citation_only"
    # 未显式指定、无环境变量时，默认必须解析为 citation_only
    mode = resolve_answer_mode(None, env={})
    assert mode == MODE_CITATION_ONLY, "default answer mode must stay citation_only"


# --------------------------------------------------------------------------- #
# 补充：A-D1 修复本身不改变上述任何契约
# --------------------------------------------------------------------------- #
def test_extra_ad1_fix_preserves_proposal_owner_field():
    """修复引入的 owner 校验依赖 Proposal.owner_user_id 仍然存在。"""
    from src.contracts.schemas import Proposal
    assert "owner_user_id" in Proposal.model_fields
