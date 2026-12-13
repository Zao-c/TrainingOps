"""RAG 检索来源选择（系统配置，不接受请求参数）。

RAG-REAL-DEFAULT-01：真实教学资产库成为 Agent 主图默认知识来源；原合成语料
是**显式回退**，绝不是「真实库没命中/不可用就静默顶上」的备用数据。

优先级（高 -> 低）
  1. 构造参数 rag_source（开发/测试/运维显式指定）
  2. 环境变量 V2_RAG_SOURCE（dev / test / 部署单独指定）
  3. 历史构造参数 use_rag：True -> "synthetic"（显式旧 CH-SYN-* 语料），
     False -> "none"（显式关掉 RAG，回到 EV-SYN-* 业务资料桩）
  4. 未传 use_rag（None）-> DEFAULT_RAG_SOURCE = "library"

安全约定
  * rag_source 只能来自服务端构造参数 / 环境变量，**绝不**来自 HTTP 请求体、
    query 或 header；客户端无法通过检索参数把默认真实库降级成合成资料。
  * 未知取值直接 FAIL_SCHEMA 失败关闭，不猜测、不回退到合成语料。
  * "none" 是第三条历史路径：rag_service=None 的 EV-SYN-* 业务资料桩，
    与 "synthetic"（注入 CourseRAGService 的 CH-SYN-* 词法索引）不同。
"""
from __future__ import annotations

import os
from typing import Any, Optional

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError
from src.rag.library_service import DEFAULT_DB as LIBRARY_DEFAULT_DB

DEFAULT_RAG_SOURCE = "library"
VALID_RAG_SOURCES = ("library", "synthetic", "none")
ENV_RAG_SOURCE = "V2_RAG_SOURCE"


def library_available(db_path: Optional[str] = None, env: Optional[dict] = None) -> bool:
    """Observable real-library status, independent of the selected source."""
    environ = os.environ if env is None else env
    p = (db_path or environ.get("V2_LIBRARY_DB") or LIBRARY_DEFAULT_DB)
    return os.path.exists(p)


def resolve_rag_source(rag_source: Optional[str] = None,
                       use_rag: Optional[bool] = None,
                       env: Optional[dict] = None) -> str:
    """解析检索来源；Unknown -> ContractError(FAIL_SCHEMA) 失败关闭。

    use_rag 是 Round-8 的历史布尔开关，**只在显式传入时**参与决策：
      * True  -> "synthetic"（旧 CH-SYN-* 词法索引，明确的旧语料回退）
      * False -> "none"（EV-SYN-* 业务资料桩，明确的无 RAG 回滚）
      * None（未传） -> 落到 DEFAULT_RAG_SOURCE = "library"
    这样既有脚本的显式 use_rag 语义完全保留，而不带该参数的调用方
    （含全部 pytest 构造）自动获得真实库默认。
    """
    candidate = rag_source
    if candidate is None:
        environ = os.environ if env is None else env
        candidate = environ.get(ENV_RAG_SOURCE) or None
    if candidate is None and use_rag is True:
        candidate = "synthetic"
    if candidate is None and use_rag is False:
        candidate = "none"
    if candidate is None:
        candidate = DEFAULT_RAG_SOURCE
    value = str(candidate).strip().lower()
    if value not in VALID_RAG_SOURCES:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "V2_RAG_SOURCE / rag_source must be one of %s, got: %s"
            % (", ".join(VALID_RAG_SOURCES), str(candidate)),
            detail={"rag_source": str(candidate),
                    "valid": list(VALID_RAG_SOURCES),
                    "note": "fail closed; never fall back to synthetic silently"},
        )
    return value


def build_rag_service(source: str, ctx: Any, *, db_path: Optional[str] = None,
                      material_scope: Any, query_mode: Optional[str] = None,
                      candidate_k: Any = None, answer_citation_k: Any = None,
                      require_published_task: Any = None,
                      publish_registry: Any = None,
                      publish_session_factory: Any = None,
                      publish_registry_prefer: Optional[str] = None):
    """按来源构造注入 build_graph(rag_service=...) 的服务实例。

    library   -> RealLibraryRAGService（真实教学资产库，SAFE-only）
    synthetic -> CourseRAGService（100% 合成 CH-SYN-* 词法索引，显式回退）
    none      -> None（EV-SYN-* 业务资料桩，历史默认路径）

    material_scope（RAG-AUTHZ-HARDEN-03）：**必填关键字，无默认值**。服务端解析
    好的 MaterialScope 原样交给 library 服务；传 None 或 empty 都是 0 命中
    （fail closed），没有「不传就等于不过滤」的默认值可用。离线维护工具若确实
    需要全库，必须显式构造 src.authz.internal.internal_scope(...) 并在此传入
    ——这是唯一能拿到无过滤行为的路径，且该符号在请求路径中由静态扫描禁止。
    synthetic / none 不接受 scope（合成语料没有班级授权概念），传了额外参数也
    不会静默忽略成放行——它会照常构造，只是不消费该值。
    """
    if source == "library":
        from src.rag.library_service import (DEFAULT_REQUIRE_PUBLISHED_TASK,
                                             RealLibraryRAGService,
                                             resolve_require_published_task)
        # RAG-QUALITY-GATE-05：查询处理模式（baseline/improved）是服务端配置，
        # 由调用方（app / runner）注入；默认 baseline，未知值 fail closed。
        # RAG-ROOT-CAUSE-03 / task-18：候选数是服务端配置（默认 3），
        # 由调用方注入；未传时服务内部回落到环境变量 V2_RAG_CANDIDATE_K / 默认 3，
        # 未知值 fail closed（见 resolve_candidate_k）。
        #
        # DELIVERY-01 / D6：任务发布资格闸门。**这是生产装配的唯一入口**
        # （app.py 的 /api/agent/turn 只从这里拿服务），因此闸门在这里
        # **显式开启**：真实库 + 课次绑定问答必须由 published_tasks 核实，
        # 查不到 / 表不存在 / 查询失败一律拒绝（fail closed）。
        #
        # 关键：这里不能用「默认值」依赖。调用方未显式传参时，本函数自己
        # 决定为 True —— 这样即使 RealLibraryRAGService 的构造默认值是
        # False（兼容测试直连构造），生产链路也**不可能**拿到关闭闸门的实例。
        # 环境变量 V2_RAG_REQUIRE_PUBLISHED_TASK 仍可显式覆盖（运维需要关时
        # 必须写清楚），未知取值 fail closed。
        # 生产装配路径的**安全基线**：闸门开启。这里刻意不读
        # DEFAULT_REQUIRE_PUBLISHED_TASK（那个常量是给「直接构造」用的兼容默认
        # 值，取 False），否则生产会跟着兼容默认值一起被关掉 —— 这正是
        # Lead 实测抓到的缺陷。生产只认两件事：本函数写死的 True，或运维
        # 通过环境变量/显式参数做出的**明确**覆盖（未知取值 fail closed）。
        PRODUCTION_REQUIRE_PUBLISHED_TASK = True
        if require_published_task is None:
            require_published = resolve_require_published_task(
                PRODUCTION_REQUIRE_PUBLISHED_TASK)
        else:
            require_published = resolve_require_published_task(
                require_published_task)
        # V2-D02 / L1：发布记录数据源（**统一权威源 = 核心库**）。
        #
        # 修复前：RealLibraryRAGService 内部写死 PublishedTaskRegistry(db_path)，
        # 只读资产库 sqlite 的 published_tasks；而 D-01 把教师发布写进核心库。
        # 两个库无同步 -> 新发布任务永远查不到 -> 学生被 fail-closed 拒绝。
        #
        # 注入优先级（都在本函数内收敛，业务层只依赖接口）：
        #   1. publish_registry 显式传入 -> 原样使用（装配层完全掌控）
        #   2. publish_session_factory 传入 -> CoreSessionPublishRegistry（生产）
        #   3. 都没有 -> 由 RealLibraryRAGService 内部按 db_path 回落资产库实现
        #      （既有测试/合成环境的兼容路径，行为逐字节不变）
        #
        # 为什么生产必须传 session_factory：核心库可能是 SQLite 也可能是
        # PostgreSQL（V2_PG_CORE_DSN）。传 session_factory 让注册表不需要知道
        # 后端是什么，也就不会出现"生产切了 PG，注册表还在拼 sqlite 路径"。
        #
        # ★ 注意：这里**不**把「没有 session_factory」当成错误而抛异常。
        #   合成路径与既有测试本就没有核心库；真正的 fail closed 由注册表
        #   实现负责（不可用时返回 None -> 下游拒绝），而不是装配层崩溃。
        registry = publish_registry
        if registry is None and publish_session_factory is not None:
            from src.rag.publish_registry import (CoreSessionPublishRegistry,
                                                  backend_of_factory)
            registry = CoreSessionPublishRegistry(
                publish_session_factory,
                backend=backend_of_factory(publish_session_factory))
        return RealLibraryRAGService(ctx, db_path=db_path,
                                     material_scope=material_scope,
                                     query_mode=query_mode,
                                     candidate_k=candidate_k,
                                     answer_citation_k=answer_citation_k,
                                     require_published_task=require_published,
                                     publish_registry=registry,
                                     publish_registry_prefer=(
                                         publish_registry_prefer or "core"))
    if source == "synthetic":
        from src.rag import CourseRAGService, build_syn_index
        return CourseRAGService(build_syn_index(), ctx)
    if source == "none":
        return None
    # Defence in depth: build_rag_service is also fail-closed when called directly.
    raise ContractError(
        FailCode.FAIL_SCHEMA,
        "unknown rag source, fail closed: " + str(source),
        detail={"rag_source": str(source), "valid": list(VALID_RAG_SOURCES)},
    )
