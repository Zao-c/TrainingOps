"""Operational health reports, independent of HTTP transport and application assembly.

The legacy health payload is a compatibility contract. Liveness is process-only;
readiness checks the two database engines and required component status. The
application owns model capability caching and supplies it through existing hooks.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Tuple

from sqlalchemy import inspect as _sa_inspect, text as _sa_text

from src.api import classes as CLS
from src.api.identity import auth_health as _auth_health
from src.authz import MATERIAL_SCOPE_CONTRACT_VERSION
from src.persistence import target as TGT
from src.rag.source import DEFAULT_RAG_SOURCE


#: /readyz 探测的"必须存在"最小表集。只查存在性，不查行数——
#: 空表是**就绪**，不是故障（空授权表就是典型例子）。
_READY_CORE_TABLES: Tuple[str, ...] = ("enrollments", "lessons", "published_tasks")
_READY_BIZ_TABLES: Tuple[str, ...] = ("equipment", "bookings")

def _router_label(router_mode: str, caps: Dict[str, Any]) -> str:
    """把「当前用哪个大脑」说成一句人话，**只从真实装配派生**。

    旧实现把 real_model 分支恒写成 "real DeepSeek flash model"，但
    scripts/run_demo.py 支持任意 OpenAI 兼容模型（例如 gemini-3.5-flash-lite），
    于是一个自建模型也会被标成 DeepSeek——这是对外的不实披露（AI-01）。

    现在：本地模式文案逐字保持不变（金标 health 场景依赖它）；真实模式下
    由 provider_family / provider_model 决定是否出现 DeepSeek 字样。
    """
    if router_mode != "real_model":
        return "deterministic keyword router (local substitute)"
    family = caps.get("provider_family")
    model = caps.get("provider_model")
    if family == "deepseek":
        return "real DeepSeek model %s (explicitly configured)" % model
    return "real configured model %s (explicitly configured)" % (model or "unknown")


def _backend_label(desc: Any, which: str) -> str:
    """Plain-language label for /api/health: never claim PostgreSQL unless real.

    Names the ACTUAL local backend (SQLAlchemy engine vs LangGraph saver) so the
    label stays literally true, while keeping the "LOCAL SUBSTITUTE" warning
    that forbids reading a SQLite run as real-PostgreSQL evidence.
    """
    d = desc if isinstance(desc, dict) else {}
    if d.get("backend") == "postgresql":
        return ("PostgreSQL " + str(d.get("host")) + ":" + str(d.get("port"))
                + "/" + str(d.get("database")) + " (" + which + ", real server)")
    engine = "SqliteSaver" if which == "checkpoint" else "SQLite"
    return (engine + " (" + which + ", LOCAL SUBSTITUTE - not a real PostgreSQL run)")


def health_snapshot(application) -> Dict[str, Any]:
    """未鉴权健康检查 + **当前到底用哪个大脑**（m04212 任务一）。

    router_mode 来自真实的构造参数，不是猜测：只有 scripts/run_demo.py
    显式传 --credential-file 时才会是 real_model。页面必须能据此显示
    「真实模型 / 本地模拟」，真实接口失败时也不能伪装成功。
    """
    # Round-9 (m04739 req.4): an UNAUTHENTICATED endpoint must not publish a
    # key fingerprint - even a hash of a secret is attack surface for
    # correlation. We expose only the boolean "a key is configured".
    targets = TGT.describe()
    # TO-04 / AI-01：能力标签**只从真实装配派生**，不再写死厂商名。
    # 本地模式下这段文案与派生结果逐字相同，因此金标 health 场景不受影响。
    caps = application.capabilities()
    h = {"ok": True, "service": "V2 local demo",
         "db": _backend_label(targets.get("core"), "core"),
         "checkpointer": _backend_label(targets.get("checkpoint"), "checkpoint"),
         "persistence": targets,
         "router": _router_label(application.router_mode, caps),
         "router_mode": application.router_mode,        # real_model | local_substitute
         "router_is_local_substitute": application.router_mode != "real_model",
         # Round-9 req.4: say WHAT the model actually does, so nobody reads a
         # green "real model" badge as "the whole page is AI-generated".
         # 派生值：真实路由只做意图分类时是 intent_routing_only；
         # 未配置任何远端模型时是 local（旧实现这里恒写 intent_routing_only，
         # 等于在本地模式下谎称有一个真模型在分类）。
         "model_role": caps["capability"],
         "model_role_note": caps["note"],
         # 与 model_role 同源的结构化版本（新增字段，旧客户端不受影响）。
         "capabilities": caps,
         "rag_enabled": application.use_rag,
         # RAG-REAL-DEFAULT-01: 「默认真实库 / 显式回退 / 库是否可用」在未鉴权
         # 健康检查里也可观测，避免前端把合成资料误当真实引用。
         "rag_source": application.rag_source,
         "rag_default": DEFAULT_RAG_SOURCE,
         # RAG-QUALITY-GATE-05：查询处理模式是**纯观测**字段（不参与放行）。
         # 默认 baseline；只有显式配置才可能是 improved。
         "rag_query_mode": application.rag_query_mode,
         "rag_library_available": application.library.available(),
         # RAG-REAL-AUTHZ-02：授权是**纯观测**字段。authz_provisioned 只说明
         # 授权表里有没有行，绝不参与任何放行判断——零行时代码仍然 fail
         # closed（0 命中 / 404），只是这里如实报告「没配置」，好让运维看见
         # 一个没配授权的部署，而不是让页面假装一切正常。
         "authz_contract_version": MATERIAL_SCOPE_CONTRACT_VERSION,
         "authz_enforced": True,
         "authz_provisioned": application._authz_provisioned(),
         # Phase 02: tell the truth about the visual channel. "not_configured"
         # means an image-bearing request degrades EXPLICITLY (the student is
         # told nobody looked at the photo) - it never silently becomes a
         # text-only turn, and it never becomes a safety verdict.
         "vision": application.vision_mode,
         "vision_role": "observation_only",
         "vision_role_note": (
             "The vision model only reports what is visible in the picture. "
             "The category and severity are derived server-side by explainable "
             "rules, every write still needs the student's own confirmation, "
             "and no model may ever mark equipment as verified safe."),
         "class_aliases": CLS.describe()["version"],
        # V2-D04：认证模式必须可观测。运维要能一眼看出这个部署用的是
        # 真实认证还是演示身份 —— 这是安全姿态的一部分，不是调试信息。
        # 只暴露非敏感项：模式/是否生产/会话语义。
        # **不暴露**限流参数（失败次数阈值/锁定窗口），否则等于告诉攻击者
        # 精确的试探节奏（见 src/auth/config.py::describe_auth 的注释）。
        "auth": _auth_health(application.auth_mode),
         # Kept as a stable machine-readable key for existing clients. It no
         # longer means "no PostgreSQL and no real model": both are exercised
         # for real now (tests/integration + scripts/demo_*). It means the
         # honest list in README still has open items.
         "halt_4_open": True,
         "halt_4_note": ("Kept for compatibility. A real PostgreSQL 16 instance and the real "
                         "deepseek-flash model are already exercised; the real teaching asset "
                         "library is now the default RAG source (SAFE-only, provenance kept). "
                         "Still open are production auth and frontend, the per-class course "
                         "authorization mapping, the real image asset index and Phase 04."),
         "open_items": ["production_auth_and_frontend",
                        "per_class_real_course_authorization",
                        "real_image_asset_index",
                        "image_asset_library_phase04"]}
    # TO-02 / ARC-01：组件级状态**刻意不放在这里**。
    #
    # /api/health 的响应体是逐字节金标（tests/golden/r22c5_pre_refactor_http.json，
    # 85 个场景，见 test_r22c5_http_equivalence.py）。往里加字段会让那条
    # 最硬的回归线变红，也会破坏既有客户端对响应结构的假设。
    # 因此组件状态只出现在新增的 /readyz 上——它是新端点，加字段零风险。
    probe = application._probe_router()
    if probe is not None:
        # Non-secret fields only. key_fingerprint is deliberately dropped
        # from this anonymous endpoint; see test_A2.
        h["router_detail"] = {
            "router_id": probe.get("router_id"),
            "model_id": probe.get("model_id"),
            "is_local_substitute": probe.get("is_local_substitute"),
            "key_configured": bool(probe.get("key_fingerprint")),
            "note": probe.get("note"),
        }
    return h

def liveness_snapshot() -> Dict[str, Any]:
    """存活探针（/healthz）：进程还能响应就 200。

    **刻意不碰任何数据库、不读任何组件状态。** 存活探针唯一要回答的
    问题是"这个进程该不该被重启"。库连不上不代表进程该被杀——那属于
    就绪问题，由 /readyz 负责把流量摘走。
    """
    return {
        "ok": True,
        "alive": True,
        "probe": "liveness",
        "service": "V2 local demo",
        "revision": os.environ.get("V2_REVISION") or "unknown",
    }

def probe_database(engine, tables: Tuple[str, ...], label: str) -> Tuple[bool, Dict[str, Any]]:
    """轻量**只读**探测：SELECT 1 + 关键表存在性。

    只查表是否存在，不查行数：**空表是就绪，不是故障**（空授权表就是
    典型场景）。探测本身不开事务写入、不建表、不触发 seed，因此可以被
    编排器以秒级频率反复调用。
    """
    try:
        with engine.connect() as conn:
            conn.execute(_sa_text("SELECT 1")).scalar()
            existing = set(_sa_inspect(conn).get_table_names())
    except Exception as exc:  # noqa: BLE001 - 就绪探测必须自己兜住故障
        # 只回异常类型名：OperationalError 的 message 常带完整 DSN（含密码）。
        return False, {"backend": label, "error": type(exc).__name__}
    missing = [t for t in tables if t not in existing]
    return (not missing), {"backend": label, "missing_tables": missing}

def readiness_snapshot(core_engine, business_engine, component_status, component_errors,
                       capabilities, probe=probe_database) -> Dict[str, Any]:
    """就绪探针（/readyz）：依赖真的可用才 200，否则 503。

    判定范围（严格只读、快速）：
      * 核心库与业务库各一条 SELECT 1 + 关键表存在性；
      * 必需核心组件（运营统计服务）装配成功。

    **可选组件（管理授权、受控问数）不参与就绪判定**：它们降级时路由
    仍能明确回答 503，属于"局部功能不可用"，不该把整个实例摘出流量。
    """
    checks: Dict[str, Any] = {}
    core_ok, core_detail = probe(
        core_engine, _READY_CORE_TABLES, "core")
    checks["core_db"] = dict(core_detail, ok=core_ok)

    biz_engine = business_engine
    if biz_engine is None:
        checks["business_db"] = {"ok": False, "backend": "unavailable",
                                 "error": "engine_unavailable"}
        biz_ok = False
    else:
        biz_ok, biz_detail = probe(
            biz_engine, _READY_BIZ_TABLES, "business")
        checks["business_db"] = dict(biz_detail, ok=biz_ok)

    components = dict(component_status)
    # 「必需」= 运营统计服务。没有它，运营汇总这一整块路由是死的。
    required_ok = components.get("ops") == "ok"
    ready = bool(core_ok and biz_ok and required_ok)
    return {
        "ok": ready,
        "ready": ready,
        "probe": "readiness",
        "service": "V2 local demo",
        "components": components,
        "component_errors": dict(component_errors),
        "checks": checks,
        "required_components": ["ops"],
        "optional_components": ["admin", "chatbi"],
        # TO-04 / AI-01：当前装配到底能用模型做什么。刻意只放在这个新
        # 端点上（/api/health 是逐字节金标，不能加字段）。
        "capabilities": capabilities(),
    }

