"""V2 学生端 / 教师端 HTTP 层（本地演示，零 Web 框架依赖）。

真实业务范围：把「服务端注入身份 → LangGraph Agent → 5 工具 → SQLite 业务库
→ 持久 Checkpoint → 脱敏 Trace」暴露成可点击的页面与 JSON 接口。

认证口径（真实实现见 src/api/http_session.py，本节不重复细节）：
- 浏览器路径：登录成功后服务端下发 `v2_session`（HttpOnly）与 `v2_csrf`
  两个 Cookie，后续请求只认 Cookie，且非安全方法必须带 `X-CSRF-Token`。
- 非浏览器路径（CLI / 自动化 / 服务间）：继续用 `X-Session-Token` 头，
  不需要 CSRF；一旦请求带了会话 Cookie 就强制进入浏览器路径，不能任选其一绕过。
- 本模块只负责：取 token、套安全响应头、转交 CSRF 校验，不自己实现鉴权。

本地替代声明：
- Web 框架用 Python 标准库 http.server.ThreadingHTTPServer（未安装 FastAPI，
  也不新增依赖），会话本身是服务端存储的真实记录，不是"预置演示会话表"。
- 业务库默认是 SQLite 文件、Checkpointer 默认是 SqliteSaver；配好 V2_PG_* 后
  两者都换成真实 PostgreSQL 16（第十轮 56/56 端到端已证明），路由可注入真实
  deepseek-flash（第十/十一轮已跑）。没有配置时一律按本地替代口径表述。
  知识检索默认接入真实教学资产库（仅 SAFE 内容、原件/转换副本显式标注来源）；
  仍未闭环的是：生产级前端、真实图片语义索引、逐班课程授权映射。
- 身份绝对不接受请求体传入：请求体出现任何 IDENTITY_FIELDS 立即 FAIL_SCHEMA
  + FAIL_AUTHZ（P01-F11），服务端按会话解析结果注入 TrustedContext。
- 请求体上限：普通 JSON 2 MiB（超限 413），图片上传 4 MiB（见
  troubleshoot.image_request_limit）；非法或重复 Content-Length、
  冲突 Transfer-Encoding 一律 400。
"""
from __future__ import annotations
from src.shared.ids import new_business_id
import importlib
import json
import os
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

# TO-02：/readyz 的只读就绪探测需要 SELECT 1 与关键表存在性检查。
# sqlalchemy 已经是本项目既有依赖（persistence 层在用），不引入新第三方库。
from sqlalchemy import inspect as _sa_inspect, text as _sa_text

from src.contracts import (
    ContractError, FailCode, ConfirmAction, TrustedContext, IDENTITY_FIELDS,
    JsonlTraceSink,
)
from src.persistence import (
    make_engine, make_session_factory, init_db, seed_synthetic_p01,
    TrainingRepository,
)
from src.persistence.seed import SYN
from src.persistence import target as TGT
from src.tools import dispatch
from src.tools.runtime import ToolRuntime
from src.api.main_page import MAIN_HTML
from src.api.practice_routes import PracticeRoutes
from src.api.teacher_workbench_routes import Workbench
from src.api.management_routes import ManagementHandlers
from src.api.frontend_routes import frontend_response
from src.api.student_learning_routes import dispatch_learning
from src.api import http_session as HS
from src.api.extended import ExtendedHandlers
from src.api.pages import STUDENT_HTML, TEACHER_HTML
from src.api.library_api import LibraryHandlers
from src.rag.source import (DEFAULT_RAG_SOURCE, build_rag_service,
                            library_available, resolve_rag_source)
from src.authz import (MATERIAL_SCOPE_CONTRACT_VERSION, material_scope_provisioned,
                      resolve_material_scope)
from src.api import classes as CLS

# ---------------------------------------------------------------------------
# V2-R22C5 / W4：职责拆分（app.py = 应用初始化 + 统一派发）
#
# 平移（不是复制）：下面这些名字的实现已搬进独立模块，本文件只做**再导出**，
# 因此 `from src.api.app import DEMO_SESSIONS` 之类的既有导入面逐字节不变。
#
#   src/api/identity.py      身份解析 + 演示会话表 + 认证姿态快照
#   src/api/state_reader.py  当前 run/task_version 解析 + 两个只读业务视图
#   src/api/agent_turn.py    POST /api/agent/turn 的完整语义（含人工确认）
#   src/api/core_handlers.py 8 条核心叶子路由的 handler
# ---------------------------------------------------------------------------
from src.api import identity as IDENT
from src.api.agent_turn import (
    AgentTurnService,
    DEFAULT_RAG_CITATION_LIMIT as DEFAULT_RAG_CITATION_LIMIT,
    interrupt_value as _interrupt_value,
    rag_citation_limit as _rag_citation_limit,
)
from src.api.core_handlers import CoreHandlers
from src.api.identity import auth_health as _auth_health
from src.api.state_reader import CurrentState

# 演示会话表：**同一个对象**（identity.DEMO_SESSIONS）。
# 历史测试会就地往这个 dict 里注入临时会话（test_d01_teacher_publish.py），
# 别名（而不是复制）保证那种注入对身份解析立即可见。
DEMO_SESSIONS: Dict[str, Dict[str, Any]] = IDENT.DEMO_SESSIONS

STATUS_BY_FAIL: Dict[str, int] = {
    "FAIL_AUTHZ": 403, "FAIL_PERMISSION_EXPIRED": 403,
    "FAIL_SCHEMA": 400, "FAIL_NOT_FOUND": 404,
    "FAIL_BUSINESS_VALIDATION": 400, "FAIL_VERSION_CONFLICT": 409,
    "FAIL_DUPLICATE_OPERATION": 409, "FAIL_LLM_ROUTE": 422,
    "FAIL_TIMEOUT": 504, "FAIL_DB": 500,
}

#: TO-DATA-01：普通 JSON 请求体上限（2 MiB）。图片上传另有 4 MiB 口径，
#: 由 troubleshoot.image_request_limit() 单独给，不走这里。
JSON_BODY_LIMIT = 2 * 1024 * 1024


def _reject_payload_too_large() -> None:
    """请求体超限：复用既有的 payload_too_large -> 413 映射（见 `_err`）。"""
    raise ContractError(
        FailCode.FAIL_SCHEMA,
        "请求体超过 %d 字节上限" % JSON_BODY_LIMIT,
        detail={"payload_too_large": True})




def _try_build_handler(module_name: str, class_name: str, session_factory):
    """按名字装配一个可选 handler；模块/类缺失时返回 None。

    为什么用 importlib 而不是顶层 import
    ------------------------------------
    V2-D01 的两个 handler 是**并行开发**的新模块。如果写成顶层 import，
    任何一方文件暂时不存在都会让整个应用起不来（连既有 11 步 E2E 都会挂），
    这会让并行开发互相阻塞。这里把它降级成「没有就不接管该路由」，
    dispatch 对 None 是 no-op，于是既有行为逐字节不变。

    装配失败只吞 ImportError/AttributeError（=「模块还没写好」这种正常状态），
    构造期抛出的真实异常照常冒泡 —— 绝不把「handler 有 bug」伪装成「没有该功能」。
    """
    try:
        mod = importlib.import_module(module_name)
    except ImportError:
        return None
    cls = getattr(mod, class_name, None)
    if cls is None:
        return None
    return cls(session_factory)


def _try_build_handler_kw(module_name: str, class_name: str, session_factory, **kwargs):
    """同上，但允许传关键字参数（V2-D04 的 AuthHandlers(mode=...) 需要）。

    单独一个函数而不是给 _try_build_handler 加 **kwargs：既有 5 个 handler
    的调用点保持逐字节不变，避免任何"顺手改到老代码"的风险。
    """
    try:
        mod = importlib.import_module(module_name)
    except ImportError:
        return None
    cls = getattr(mod, class_name, None)
    if cls is None:
        return None
    return cls(session_factory, **kwargs)


def _try_build_attr(module_name: str, attr_name: str, *args, **kwargs):
    """装配一个可选模块级函数/类（如 AuthService(session_factory)）。

    与 _try_build_handler 同理：模块缺失 -> None（降级），构造期真实异常冒泡。
    """
    try:
        mod = importlib.import_module(module_name)
    except ImportError:
        return None
    attr = getattr(mod, attr_name, None)
    if attr is None:
        return None
    return attr(*args, **kwargs)


def _try_build_module(module_name: str):
    """装配一个可选的**纯函数模块**（如 src.auth.rbac）。

    返回模块对象本身；缺失时返回 None。调用方必须判空。
    rbac 全是函数（resolve_class_scope / build_trusted_context），
    没有需要构造的类，所以不能走 handler 那条路。
    """
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


#: /readyz 探测的"必须存在"最小表集。只查存在性，不查行数——
#: 空表是**就绪**，不是故障（空授权表就是典型例子）。
_READY_CORE_TABLES: Tuple[str, ...] = ("enrollments", "lessons", "published_tasks")
_READY_BIZ_TABLES: Tuple[str, ...] = ("equipment", "bookings")

#: 可选组件的路由前缀（降级占位按它判定"这确实是我的路由"）。
_OPS_PREFIXES: Tuple[str, ...] = ("/api/teacher/ops",)
_CHATBI_PREFIXES: Tuple[str, ...] = ("/api/teacher/ops/ask",)
_ADMIN_PREFIXES: Tuple[str, ...] = ("/api/admin",)


class _DegradedComponent:
    """可选组件装配失败时的**降级占位**：路由还在，但明确回答 503。

    TO-02 / ARC-01：把"这个组件坏了"与"没有这个路由"区分开。

    为什么不直接留 None 让它落到 404：
      404 的意思是"你请求的东西不存在"，会让客户端和运维都以为路由写错了
      或版本没发布；而真实情况是**这个功能暂时不可用，其它功能好着**。
      503 + component 字段才能让人一眼定位是谁坏了。
    """

    def __init__(self, name: str, prefixes: Tuple[str, ...]):
        self.name = name
        self.prefixes = prefixes

    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: Any, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if not any(pathname == pre or pathname.startswith(pre + "/")
                   for pre in self.prefixes):
            return None
        return 503, {
            "ok": False,
            # FailCode 是 10 值冻结契约（ADR-D04-7），不新增值；
            # 这里用 FAIL_DB 表达"依赖不可用"，真正的语义由 degraded/component 承载。
            "fail_code": "FAIL_DB",
            "degraded": True,
            "component": self.name,
            "message": ("this optional component is temporarily unavailable; "
                        "the rest of the operations views keep working"),
        }


def _json(status: int, obj: Any) -> Tuple[int, Dict[str, str], bytes]:
    body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    return status, {"Content-Type": "application/json; charset=utf-8",
                    "Content-Length": str(len(body))}, body


def _html(body: str) -> Tuple[int, Dict[str, str], bytes]:
    data = body.encode("utf-8")
    return 200, {"Content-Type": "text/html; charset=utf-8",
                 "Content-Length": str(len(data))}, data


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


def _err(exc: ContractError) -> Tuple[int, Dict[str, str], bytes]:
    code = exc.fail_code.value
    status = STATUS_BY_FAIL.get(code, 400)
    # V2-D04：区分 401（没有有效凭据）与 403（有身份但无权限）。
    #
    # 为什么不在 STATUS_BY_FAIL 里区分：
    # 那张表是"FailCode -> 状态码"的**全局**映射，改造它会把 D-01/D-03 里
    # 所有"已登录但跨班"的 FAIL_AUTHZ 一起变成 401，破坏既有 15 项安全矩阵
    # 对 403 的断言。所以用**逐次显式标记**（detail.unauthenticated）表达
    # "这一次是身份缺失，不是权限不足"。
    #
    # 注意：标记只影响状态码，fail_code 仍是 FAIL_AUTHZ —— FailCode 是
    # 10 值冻结契约，不新增值（ADR-D04-7）。
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    if detail.get("unauthenticated"):
        status = 401
    elif detail.get("payload_too_large"):
        status = 413
    return _json(status, {
        "ok": False, "fail_code": code, "message": exc.message,
        "detail": exc.detail,
    })


class V2Application:
    """The whole V2 demo application. One instance = one SQLite business DB
    + one persistent Checkpoint DB + one desensitised JSONL trace file."""

    def __init__(self, db_path: str, ckpt_path: str, trace_path: str,
                 router_factory=None, use_rag: Optional[bool] = None,
                 vision_factory=None, rag_source: Optional[str] = None,
                 rag_query_mode: Optional[str] = None,
                 enable_memory: Optional[bool] = None):
        self.db_path = db_path
        self.ckpt_path = ckpt_path
        self.trace_path = trace_path
        # Round-9: the URL is resolved in ONE place (src/persistence/target.py).
        # With no V2_PG_* environment variable this is byte-for-byte the old
        # SQLite file URL, so every pre-existing test is unaffected.
        url = TGT.core_url(db_path)
        self.engine = make_engine(url)
        self.Session = make_session_factory(self.engine)
        # V2-D04：auth 表复用 persistence 的 Base（见 src/auth/models.py 的设计说明），
        # 因此它们只有在**本模块被 import 过**之后才会被 create_all 看见。
        # 此前 auth.models 从未被任何启动路径 import，于是全新库上：
        #   ① create_all 不建 users / auth_sessions / auth_login_attempts；
        #   ② 每个请求的 resolve() 查 auth_sessions 直接 OperationalError -> 500。
        # 既有测试都用预先建表的库或绕过 HTTP，所以一直没暴露。
        # 显式 import 一次是 auth/models.py 注释里写明的接入方式。
        try:
            import src.auth.models  # noqa: F401  （仅为注册到 Base.metadata）
        except Exception:
            pass  # auth 模块可缺省；缺省时既有路由不受影响（与 _try_build_handler 同策略）
        init_db(self.engine, seed_synthetic_p01)
        self.trace = JsonlTraceSink(trace_path)
        # Round-7: optional real-model router factory. DEFAULT None -> the
        # deterministic LOCAL SUBSTITUTE, i.e. no paid API behind HTTP unless a
        # caller (a demo script, never the shipped server) explicitly injects one.
        self.router_factory = router_factory
        # Round-8 (m04212 task 1): the page must SAY which brain answered. This
        # is configuration truth, not a guess: a factory is only ever passed by
        # scripts/run_demo.py --credential-file, i.e. an explicit operator action.
        self.router_mode = "real_model" if router_factory is not None else "local_substitute"
        # RAG-REAL-DEFAULT-01: 真实教学资产库是 Agent 主图的**默认**知识来源。
        # 检索来源是系统配置（构造参数 rag_source / 环境变量 V2_RAG_SOURCE），
        # 绝不读 HTTP 请求体、query 或 header；未知取值 FAIL_SCHEMA 失败关闭。
        # 历史开关 use_rag 只在显式传入时生效：True -> synthetic（旧 CH-SYN-*），
        # False -> none（旧 EV-SYN-* 业务资料桩），未传 -> library。
        self.rag_source = resolve_rag_source(rag_source=rag_source, use_rag=use_rag)
        self.use_rag = (self.rag_source != "none")
        # RAG-QUALITY-GATE-05：检索**查询处理**灰度开关（与 rag_source 正交）。
        # 服务端配置（构造参数 > V2_RAG_QUERY_MODE），默认 baseline；
        # 未知值 FAIL_SCHEMA 失败关闭。绝不读 HTTP 请求体。
        from src.rag.library_service import resolve_query_mode
        self.rag_query_mode = resolve_query_mode(rag_query_mode)
        # Phase 02: optional REAL vision client factory. DEFAULT None means this
        # deployment has no visual model wired: an image-bearing request is then
        # answered with an explicit "vision_not_configured" degradation, never
        # with a silent pretend-observation.
        self.vision_factory = vision_factory
        self.vision_mode = ("real_vision_model" if vision_factory is not None
                            else "not_configured")
        self._router_probe = None
        # TO-04：能力披露用的路由实例缓存（构造一次，绝不调用 API）。
        self._capability_probe = None
        # 能力说明的实例级缓存：/api/health 与 /readyz 共用同一份结果。
        self._capabilities_cache = None
        # V2-D05 / R-2：逐请求的 (method, path) 上下文（threading.local 隔离并发）。
        self._req = threading.local()
        # 四个辅助 bounded context 的集成层（各自独立实例，绝不与核心域共用 Base）。
        self.extended = ExtendedHandlers(db_path, core_session_factory=self.Session)
        self.practice = PracticeRoutes(self.extended)
        self.workbench = Workbench(self.Session, self.practice)
        self.memory = None
        if enable_memory is None:
            enable_memory = os.getenv("V2_MEMORY_ENABLED") == "1"
        if enable_memory:
            from src.api.memory_routes import MemoryHandlers

            self.memory = MemoryHandlers(self.engine, self.Session, self.extended.Session)
        # V2-D01：教师发布 / 学生领取 handler。装配失败（例如模块尚未落地）
        # 一律降级为 None，绝不因为一个可选模块 import 失败而拖垮整个应用；
        # dispatch 侧对 None 是 no-op，因此这是真正的向后兼容。
        # WP03-B（TA-29）：方案发布需要**同时**持有两个域的入口——核心域的
        # 课次/方案服务，以及业务域的资源树服务。两者不是同一个 session factory，
        # 因此协调层必须由掌握两边的装配层构造，而不是让 handler 自己去找。
        # 依旧是可选装配：拿不到业务域时 coordinator=None，发布路由明确 503 式
        # 失败（FAIL_DB），绝不假装成功。
        _plan_coordinator = None
        try:
            from src.teaching.lesson import LessonService as _LessonService
            from src.teaching.plan_publish import PlanPublishCoordinator as _Coord
            _resource_tree = getattr(self.extended, "resource_tree", None)
            if _resource_tree is not None:
                from src.tasks.publish import PublishService as _PublishService
                _plan_coordinator = _Coord(self.Session, _resource_tree,
                                           _LessonService(self.Session),
                                           publish_service=_PublishService(self.Session))
        except Exception:
            _plan_coordinator = None
        self.teacher_tasks = _try_build_handler_kw(
            "src.api.teacher_task_routes", "TeacherTaskHandlers", self.Session,
            coordinator=_plan_coordinator) or _try_build_handler(
                "src.api.teacher_task_routes", "TeacherTaskHandlers", self.Session)
        self.student_tasks = _try_build_handler("src.api.student_task_routes",
                                                "StudentTaskHandlers", self.Session)
        # V2-D03-TEACHER-WORKBENCH：教师工作台（看板统计 + 批量核验）。
        # 同样是「可选装配」：模块缺失时降级为 None，dispatch 对 None 是 no-op，
        # 因此既有 11 步教学链与全部历史测试的路由表逐字节不变。
        self.teacher_dashboard = _try_build_handler(
            "src.api.teacher_dashboard_routes", "TeacherDashboardHandlers", self.Session)
        self.teacher_reviews = _try_build_handler(
            "src.api.teacher_review_routes", "TeacherReviewHandlers", self.Session)
        # 阶段 3：运营看板（设备使用 / 任务完成 / 异常工单，纯只读）。
        # 需要**两个**会话：任务与训练记录在核心库，设备使用/预约/报修在业务库。
        # 业务库会话从 extended.resource_tree.Session 借道——那是装配层已有的
        # 业务库 sessionmaker，不在这里另建引擎（另建会连到不同的库文件）。
        # ------------------------------------------------------------------
        # TO-02 / ARC-01：运营汇总、管理授权、受控问数**分别**装配。
        #
        # 改造前这三者塞在同一个 try 块里：问数（或管理）构造期抛异常，
        # except 会把 teacher_ops 也一起清成 None —— 于是一个可选模块的故障
        # 连带关掉了运营汇总与管理授权，而健康检查照样报 200。
        #
        # 现在：
        #   ① 先构造**共享统计服务**（口径一致的唯一来源）；
        #   ② 再把三个 handler 各自独立包进自己的 try；
        #   ③ 每个组件的成败记进 component_status（ok / degraded / unavailable）。
        #
        # 关键不变量：任何**一个**组件失败，绝不把另一个已经装配好的组件清空。
        # ------------------------------------------------------------------
        self.teacher_ops = None
        self.management = None
        self.teacher_chatbi = None
        # 组件级健康快照。键固定，值只有三种：
        #   ok          —— 装配成功，路由可用
        #   degraded    —— 装配失败，路由仍在但明确返回 503
        #   unavailable —— 依赖不可用（例如业务库会话拿不到），无法装配
        self.component_status: Dict[str, str] = {
            "ops": "unavailable",
            "admin": "unavailable",
            "chatbi": "unavailable",
        }
        # 脱敏后的失败原因：只记异常**类型名**，绝不记 message。
        # message 里可能带本机路径或 DSN，而 component_status 会进健康响应。
        self.component_errors: Dict[str, str] = {}

        _ops_service = None
        _biz_sf = getattr(getattr(self.extended, "resource_tree", None),
                          "Session", None)
        try:
            from src.api.ops_dashboard_routes import (
                OpsDashboardHandlers as _ODH,
            )
            if _biz_sf is not None:
                # 共享统计服务由运营汇总 handler 持有（它就是 OpsDashboardService
                # 的装配点），问数与管理授权复用**同一个实例**，口径才可能一致。
                self.teacher_ops = _ODH(self.Session, _biz_sf)
                _ops_service = self.teacher_ops.service
                self.component_status["ops"] = "ok"
        except Exception as exc:  # noqa: BLE001 - 单组件故障必须被隔离
            self.teacher_ops = None
            _ops_service = None
            self.component_status["ops"] = "degraded"
            self.component_errors["ops"] = type(exc).__name__

        # 管理授权：只依赖统计服务。它自己失败不能影响运营汇总。
        try:
            if _ops_service is None:
                raise RuntimeError("operations statistics service is unavailable")
            self.management = ManagementHandlers(_ops_service)
            self.component_status["admin"] = "ok"
        except Exception as exc:  # noqa: BLE001 - 单组件故障必须被隔离
            self.management = _DegradedComponent("admin", _ADMIN_PREFIXES)
            self.component_status["admin"] = "degraded"
            self.component_errors["admin"] = type(exc).__name__

        # 受控问数：同样只依赖统计服务。这是本轮最典型的故障隔离场景——
        # 问数装配失败时，运营汇总与管理授权**必须**继续正常返回 200。
        try:
            if _ops_service is None:
                raise RuntimeError("operations statistics service is unavailable")
            from src.api.ops_chatbi_routes import (
                OpsChatBIHandlers as _OCH,
            )
            self.teacher_chatbi = _OCH(_ops_service)
            self.component_status["chatbi"] = "ok"
        except Exception as exc:  # noqa: BLE001 - 单组件故障必须被隔离
            self.teacher_chatbi = _DegradedComponent("chatbi", _CHATBI_PREFIXES)
            self.component_status["chatbi"] = "degraded"
            self.component_errors["chatbi"] = type(exc).__name__

        # ------------------------------------------------------------------
        # WP04 / WP05：教师目标图与四类事实的**正式 HTTP 入口**。
        #
        # 为什么必须在这里装配（而不是让 handler 自己建）：
        #   目标图需要同时持有 core 会话（课次/方案）、business 资源树
        #   （档期判定）、以及 WP03 协调器（批准后落库）。三者是不同对象，
        #   只有装配层同时看得到它们。
        #
        # 依旧是可选装配：拿不到任何一边就降级为 None，dispatch 对 None 是
        # no-op，因此既有路由表逐字节不变。
        # ------------------------------------------------------------------
        self.teacher_goal = None
        try:
            from src.api.teacher_goal_routes import TeacherGoalHandlers as _TGH
            from src.teaching.lesson import LessonService as _LS2
            from src.teaching.student_facts import StudentFactsService as _SFS
            from src.teaching.teacher_goal import TeacherGoalGraph as _TGG
            _tree2 = getattr(self.extended, "resource_tree", None)
            if _tree2 is not None:
                _lessons2 = _LS2(self.Session)
                _facts2 = _SFS(self.Session, _tree2.Session)
                _graph2 = _TGG(
                    self.Session, _tree2, _lessons2,
                    material_scope_resolver=self.material_scope_for,
                    coordinator=_plan_coordinator)
                self.teacher_goal = _TGH(self.Session, _graph2, _facts2)
        except Exception:
            self.teacher_goal = None

        # ------------------------------------------------------------------
        # V2-D04-AUTH-RBAC：真实身份认证装配
        #
        # 关键设计（见 docs/specs/D-04-IDENTITY-CONTRACT.md）：
        #   * 认证模式在**构造期**解析一次。若配置非法（例如 production + demo），
        #     resolve_auth_mode() 抛 AuthConfigError，进程直接起不来 —— 这是
        #     刻意的 fail fast：配置错了不该"先跑起来再说"。
        #   * demo 模式下 auth 仍装配（/api/auth/me 可用），但 /api/auth/login
        #     明确返回 400：不提供第二套身份源，否则"我现在到底是谁"不可判定。
        #   * 所有 auth 模块都可选装配：任何一个 import 失败都不拖垮既有路由，
        #    与 D-01/D-03 的 _try_build_handler 策略一致。
        # ------------------------------------------------------------------
        from src.auth import AUTH_MODE_DEMO, AUTH_MODE_REAL
        from src.auth import resolve_auth_mode
        self.auth_mode = resolve_auth_mode()          # 可能抛 AuthConfigError（预期行为）
        self.auth_mode_is_demo = (self.auth_mode == AUTH_MODE_DEMO)
        self.auth_mode_is_real = (self.auth_mode == AUTH_MODE_REAL)
        # 装配 AuthService（登录/登出/校验）与 RBAC（身份 -> 权限的唯一推导点）。
        self.auth_service = _try_build_attr(
            "src.auth.service", "AuthService", self.Session)
        self.auth_rbac = _try_build_module("src.auth.rbac")
        self.auth_routes = _try_build_handler_kw(
            "src.api.auth_routes", "AuthHandlers", self.Session, mode=self.auth_mode)
        # 真实教学资产库（assets/real/library.db）。路径可用 V2_LIBRARY_DB 覆盖；
        # 库不存在时所有 /api/library/* 明确返回 503，绝不退回合成样例冒充真实数据。
        #
        # RAG-REAL-AUTHZ-02：把「班级 -> 课程 -> 资料」授权集合接到每一个真实库
        # 入口（/api/library/*、/api/rag/library、/api/rag/search?scope=library）。
        # resolver 由服务端装配，签名只有 ctx —— 客户端没有任何参数可以放宽范围。
        # 解析失败/无授权行一律 fail closed 成空 scope（0 命中、404），
        # 绝不从「数据缺失」推导出「放行」。
        #
        # RAG-AUTHZ-HARDEN-03：授权**写**入口（grant/revoke）需要 core 库 session。
        # 注入 authz_session_factory 后两个写路由才可用；不注入时它们一律 503
        # （fail closed），绝不假装成功。管理员身份在 src/authz/admin.py 里判定，
        # 装配层只提供 session，不参与授权决策。
        self.library = LibraryHandlers(scope_resolver=self.material_scope_for,
                                       authz_session_factory=self.Session)

        # ------------------------------------------------------------------
        # T1：手册排障闭环 + 赛规结构化巡检的正式 HTTP 入口。
        #
        # 为什么用 _try_build_handler 而不是顶层 import：
        #   与 D-01/D-03 同一套可选装配策略。这两个 handler 是本轮新增模块，
        #   顶层 import 会让「模块暂时缺失」直接拖垮整个应用（连既有 11 步
        #   E2E 都起不来）。装配失败降级为 None，dispatch 对 None 是 no-op，
        #   既有路由表逐字节不变。
        #
        # 为什么两者都只需要一个 session_factory：
        #   排障状态机与巡检引擎都不写主业务表——排障只写自己的流程表与
        #   pending 提案（绝不写 teacher_verified），巡检是纯只读判定。
        #   因此它们不该拿到额外的业务库会话，也就不给它们绕过边界的可能。
        # ------------------------------------------------------------------
        self.troubleshoot = _try_build_handler(
            "src.api.troubleshoot_routes", "TroubleshootHandlers", self.Session)
        self.competition = _try_build_handler(
            "src.api.competition_routes", "CompetitionHandlers", self.Session)

        # ------------------------------------------------------------------
        # V2-R22C5 / W4：把「身份 / 业务上下文 / Agent 一轮对话 / 核心路由」
        # 装配成四个对象。app.py 从这一行开始只负责**初始化与派发**。
        #
        # 装配顺序是刻意的：identity 依赖 auth_* 与 self._req（CSRF 需要每请求
        # 的 method/path），state 依赖 extended（教师核验行在 business 库），
        # agent_turn 依赖 state + library + material_scope_for。
        # 所有依赖都是**同一个对象引用**，没有复制任何服务实例。
        # ------------------------------------------------------------------
        self.identity = IDENT.IdentityResolver(
            auth_mode=self.auth_mode,
            auth_service=self.auth_service,
            auth_rbac=self.auth_rbac,
            session_factory=self.Session,
            demo_sessions=DEMO_SESSIONS,
            req_context=self._req,
        )
        self.state = CurrentState(
            session_factory=self.Session,
            trace_sink=self.trace,
            trace_path=self.trace_path,
            demo_sessions=DEMO_SESSIONS,
            extended=self.extended,
            json_response=_json,
        )
        self.agent_turn = AgentTurnService(
            session_factory=self.Session,
            extended=self.extended,
            router_factory=self.router_factory,
            router_mode=self.router_mode,
            vision_factory=self.vision_factory,
            vision_mode=self.vision_mode,
            rag_source=self.rag_source,
            rag_query_mode=self.rag_query_mode,
            material_scope_for=self.material_scope_for,
            library=self.library,
            state_reader=self.state,
            ckpt_path=self.ckpt_path,
            db_path=self.db_path,
            json_response=_json,
        )
        self.core = CoreHandlers(
            state_reader=self.state,
            agent_turn=self.agent_turn,
            json_response=_json,
            auth_mode=self.auth_mode,
            auth_mode_is_demo=self.auth_mode_is_demo,
            auth_mode_is_real=self.auth_mode_is_real,
            demo_sessions=DEMO_SESSIONS,
        )

    # ---------- 授权装配（RAG-REAL-AUTHZ-02） ----------
    def material_scope_for(self, ctx: Any) -> Any:
        """TrustedContext -> MaterialScope，唯一来源是 ctx.class_scope_ids。

        这是**装配层**而不是业务层：真正的解析在 src/authz/scope.py 的
        resolve_material_scope(session, ctx)，它不接收任何客户端参数。
        这里只负责开一个 core 库 session 并调用它；异常由调用方（LibraryHandlers）
        兜底成空 scope，本方法不吞异常、也不返回「不限」。
        """
        with self.Session() as s:
            return resolve_material_scope(s, ctx)

    def _authz_provisioned(self) -> bool:
        """纯观测：授权表里到底有没有行（不参与放行判断，见 health 注释）。"""
        try:
            with self.Session() as s:
                return bool(material_scope_provisioned(s))
        except Exception:
            return False

    # ---------- health / brain badge ----------
    def health(self) -> Dict[str, Any]:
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
        caps = self.capabilities()
        h = {"ok": True, "service": "V2 local demo",
             "db": _backend_label(targets.get("core"), "core"),
             "checkpointer": _backend_label(targets.get("checkpoint"), "checkpoint"),
             "persistence": targets,
             "router": _router_label(self.router_mode, caps),
             "router_mode": self.router_mode,        # real_model | local_substitute
             "router_is_local_substitute": self.router_mode != "real_model",
             # Round-9 req.4: say WHAT the model actually does, so nobody reads a
             # green "real model" badge as "the whole page is AI-generated".
             # 派生值：真实路由只做意图分类时是 intent_routing_only；
             # 未配置任何远端模型时是 local（旧实现这里恒写 intent_routing_only，
             # 等于在本地模式下谎称有一个真模型在分类）。
             "model_role": caps["capability"],
             "model_role_note": caps["note"],
             # 与 model_role 同源的结构化版本（新增字段，旧客户端不受影响）。
             "capabilities": caps,
             "rag_enabled": self.use_rag,
             # RAG-REAL-DEFAULT-01: 「默认真实库 / 显式回退 / 库是否可用」在未鉴权
             # 健康检查里也可观测，避免前端把合成资料误当真实引用。
             "rag_source": self.rag_source,
             "rag_default": DEFAULT_RAG_SOURCE,
             # RAG-QUALITY-GATE-05：查询处理模式是**纯观测**字段（不参与放行）。
             # 默认 baseline；只有显式配置才可能是 improved。
             "rag_query_mode": self.rag_query_mode,
             "rag_library_available": self.library.available(),
             # RAG-REAL-AUTHZ-02：授权是**纯观测**字段。authz_provisioned 只说明
             # 授权表里有没有行，绝不参与任何放行判断——零行时代码仍然 fail
             # closed（0 命中 / 404），只是这里如实报告「没配置」，好让运维看见
             # 一个没配授权的部署，而不是让页面假装一切正常。
             "authz_contract_version": MATERIAL_SCOPE_CONTRACT_VERSION,
             "authz_enforced": True,
             "authz_provisioned": self._authz_provisioned(),
             # Phase 02: tell the truth about the visual channel. "not_configured"
             # means an image-bearing request degrades EXPLICITLY (the student is
             # told nobody looked at the photo) - it never silently becomes a
             # text-only turn, and it never becomes a safety verdict.
             "vision": self.vision_mode,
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
            "auth": _auth_health(self.auth_mode),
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
        probe = self._probe_router()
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

    # TO-04 / AI-01：能力披露。
    #
    # 供 /api/health 与 /readyz 共用。
    #
    # 注：最初只为规避 /api/health 的逐字节金标（tests/golden/r22c5_pre_refactor_http.json，
    # 85 个场景）而只挂 /readyz，结果让 /api/health 继续对外说假话——而这正是
    # AI-01 要消灭的缺陷。复审后改为：/api/health 也接入派生结果，并且**只重采
    # 金标中的 health 一个场景**（其余 84 个场景逐字节不变，test_r22c5_http_equivalence
    # 仍在守护它们）。
    #
    # 内容**只从真实装配的实例派生**：路由实例 + 课件答疑实例。绝不写死厂商
    # 名，绝不回传 key / 指纹 / base_url / 本地路径。
    def capabilities(self) -> Dict[str, Any]:
        """返回无敏感信息的模型能力说明（纯观测，不触发任何模型调用）。

        结果按实例缓存：/api/health 与 /readyz 都会调用它，而真实模式下
        describe_capabilities 需要先构造一次路由客户端。装配在进程生命周期内
        不变，因此缓存既省掉重复构造，也保证两个端点永远说同一句话。
        """
        cached = getattr(self, "_capabilities_cache", None)
        if cached is not None:
            return cached
        result = self._describe_capabilities_now()
        self._capabilities_cache = result
        return result

    def _describe_capabilities_now(self) -> Dict[str, Any]:
        """实际计算能力说明（不做缓存；仅供 capabilities() 调用一次）。"""
        from src.agent.model_router import describe_capabilities

        if self.router_mode != "real_model":
            return describe_capabilities(None)
        probe_router = None
        try:
            # 复用 _probe_router 的构造缓存语义：describe() 不联网，但构造一次
            # 就够了，避免每次探测都重建客户端。
            probe_router = self._capability_router()
        except Exception as exc:  # noqa: BLE001 - 能力披露不得让探针失败
            return {"capability": "unavailable",
                    "provider_family": "unknown",
                    "provider_model": None,
                    "error": type(exc).__name__,
                    "remote_calls": False,
                    "note": "The configured model could not be described; "
                            "treat it as unavailable rather than AI success."}
        return describe_capabilities(probe_router)

    def _capability_router(self):
        """构造（并缓存）一次真实路由实例，仅用于能力披露。"""
        if getattr(self, "_capability_probe", None) is not None:
            return self._capability_probe
        self._capability_probe = self.router_factory()
        return self._capability_probe

    def _probe_router(self):
        """Construct the configured router ONCE to describe it. Never calls the API."""
        if self.router_mode != "real_model":
            return None
        if self._router_probe is not None:
            return self._router_probe
        try:
            r = self.router_factory()
            self._router_probe = r.describe() if hasattr(r, "describe") else {"router_id": type(r).__name__}
        except Exception as exc:  # noqa: BLE001 - health must not crash the page
            self._router_probe = {"router_id": "unavailable",
                                  "error": type(exc).__name__}
        return self._router_probe

    # ------------------------------------------------------------------
    # TO-02 / PERF-01：存活探针与就绪探针**分层**。
    #
    # 为什么必须分开：
    #   改造前只有一个健康接口，而它吞掉数据库异常继续报 ok=true ——
    #   核心库真的挂了，首页 500，健康检查却全绿；反过来，如果把数据库
    #   探测塞进唯一的健康接口，一次慢查询就会让编排器判定进程已死并重启，
    #   把"依赖抖动"升级成"反复重启"，反而扩大故障面。
    # ------------------------------------------------------------------
    def liveness(self) -> Dict[str, Any]:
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

    @staticmethod
    def _probe_database(engine, tables: Tuple[str, ...], label: str) -> Tuple[bool, Dict[str, Any]]:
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

    def readiness(self) -> Dict[str, Any]:
        """就绪探针（/readyz）：依赖真的可用才 200，否则 503。

        判定范围（严格只读、快速）：
          * 核心库与业务库各一条 SELECT 1 + 关键表存在性；
          * 必需核心组件（运营统计服务）装配成功。

        **可选组件（管理授权、受控问数）不参与就绪判定**：它们降级时路由
        仍能明确回答 503，属于"局部功能不可用"，不该把整个实例摘出流量。
        """
        checks: Dict[str, Any] = {}
        core_ok, core_detail = self._probe_database(
            self.engine, _READY_CORE_TABLES, "core")
        checks["core_db"] = dict(core_detail, ok=core_ok)

        biz_engine = getattr(self.extended, "bus_engine", None)
        if biz_engine is None:
            checks["business_db"] = {"ok": False, "backend": "unavailable",
                                     "error": "engine_unavailable"}
            biz_ok = False
        else:
            biz_ok, biz_detail = self._probe_database(
                biz_engine, _READY_BIZ_TABLES, "business")
            checks["business_db"] = dict(biz_detail, ok=biz_ok)

        components = dict(getattr(self, "component_status", {}))
        # 「必需」= 运营统计服务。没有它，运营汇总这一整块路由是死的。
        required_ok = components.get("ops") == "ok"
        ready = bool(core_ok and biz_ok and required_ok)
        return {
            "ok": ready,
            "ready": ready,
            "probe": "readiness",
            "service": "V2 local demo",
            "components": components,
            "component_errors": dict(getattr(self, "component_errors", {})),
            "checks": checks,
            "required_components": ["ops"],
            "optional_components": ["admin", "chatbi"],
            # TO-04 / AI-01：当前装配到底能用模型做什么。刻意只放在这个新
            # 端点上（/api/health 是逐字节金标，不能加字段）。
            "capabilities": self.capabilities(),
        }

    # ---------- identity ----------
    def resolve(self, headers: Dict[str, str]) -> TrustedContext:
        """HTTP 请求 -> TrustedContext。V2Application 上的**兼容入口**。

        V2-R22C5 / W4：实现已平移到 src/api/identity.py::IdentityResolver，
        并且是**全系统唯一的身份产生点**（这里只是转发，不存在第二份实现）。

        为什么不直接把方法删掉、让调用方改去用 resolver：
          * 大量既有测试与验收脚本直接调 app.resolve()（见 scripts/review_round21h_*）,
            它已经是事实上的公共装配面；
          * 保留一层转发不改任何调用方，风险为零。
        """
        return self.identity.resolve(headers)

    @staticmethod
    def _load_user(session, user_id: str):
        """兼容入口：转发到 IdentityResolver._load_user（同一实现）。"""
        return IDENT.IdentityResolver._load_user(session, user_id)

    @staticmethod
    def reject_identity(body: Dict[str, Any]) -> None:
        """P01-F11 at the HTTP boundary. Identity is server-injected only."""
        leaked = sorted(set(body or {}) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "identity fields are server-injected and cannot appear in a request body: "
                + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked, "also": FailCode.FAIL_AUTHZ.value})

    def _image_request_limit(self, method: str, pathname: str) -> Optional[int]:
        handler = getattr(self, "troubleshoot", None)
        return handler.image_request_limit(method, pathname) if handler is not None else None

    # ---------- dispatch ----------
    def dispatch(self, method: str, raw_path: str,
                 headers: Dict[str, str], body_bytes: bytes) -> Tuple[int, Dict[str, str], bytes]:
        """V2-D05 / R-2：统一响应头装配（安全头 / CSP / Set-Cookie）。

        这一层只加工**响应头**，不改任何业务路由的返回体：
          * 所有响应带 X-Content-Type-Options / X-Frame-Options /
            Referrer-Policy / Cache-Control / Content-Security-Policy；
          * HTML 响应把随机 nonce 注入内联 <script nonce>，使 CSP 可用且
            不留 'unsafe-inline'；
          * 合并 auth_routes 本请求待下发的 Set-Cookie（登录/登出）。
        业务实现全部留在 _dispatch_inner()，本方法不含任何鉴权决策。
        """
        status, hdrs, body = self._dispatch_inner(
            method, raw_path, headers, body_bytes)
        merged: Dict[str, Any] = dict(hdrs or {})
        safe = HS.security_headers()
        for k, v in safe.items():
            merged.setdefault(k, v)
        csp = str(merged.get("Content-Security-Policy") or "")
        # HTML 响应：注入 nonce 到内联 script，让 CSP 不放行 unsafe-inline。
        ctype = str(merged.get("Content-Type") or "")
        if "text/html" in ctype and "nonce-" in csp:
            nonce = csp.split("nonce-", 1)[1].split("'", 1)[0]
            body = HS.inject_nonce(body.decode("utf-8"), nonce).encode("utf-8")
            merged["Content-Length"] = str(len(body))
        # 本请求的 Set-Cookie（登录下发 / 登出清理）。
        if self.auth_routes is not None:
            pending = self.auth_routes.take_pending_headers()
            for k, v in pending.items():
                merged[k] = v
        return status, merged, body

    def _dispatch_inner(self, method: str, raw_path: str,
                        headers: Dict[str, str], body_bytes: bytes) -> Tuple[int, Dict[str, str], bytes]:
        parts = urlsplit(raw_path or "/")
        pathname = parts.path
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        # V2-D05 / R-2：把方法/路径记到实例上供 resolve() 做 CSRF 判定。
        # dispatch() 是逐请求调用（ThreadingHTTPServer 每请求一个线程），
        # 用 threading.local 避免并发串扰。
        self._req.method = method
        self._req.path = pathname
        try:
            frontend = frontend_response(method, pathname)
            if frontend is not None:
                return frontend
            if method == "GET" and pathname in ("/", "/index.html", "/student"):
                return _html(STUDENT_HTML)
            if method == "GET" and pathname == "/teacher":
                return _html(TEACHER_HTML)
            if method == "GET" and pathname == "/main":
                return _html(MAIN_HTML)
            # 阶段 3：运营看板页面。独立成页，不改动既有 / 与 /teacher 的 HTML。
            if method == "GET" and pathname == "/ops":
                try:
                    from src.api.ops_page import ops_page_html
                    return _html(ops_page_html())
                except Exception:
                    pass  # 页面模块缺失 -> 落到 404，不影响既有页面
            if method == "GET" and pathname == "/api/health":
                return _json(200, self.health())
            # TO-02：探针分层。/healthz 只证明进程活着；/readyz（别名
            # /api/ready）证明依赖可用。两者都是匿名端点，与 /api/health 一致。
            if method == "GET" and pathname == "/healthz":
                return _json(200, self.liveness())
            if method == "GET" and pathname in ("/readyz", "/api/ready"):
                report = self.readiness()
                return _json(200 if report["ok"] else 503, report)

            # ------------------------------------------------------------------
            # V2-D04：**登录必须在身份解析之前**。
            #
            # 登录请求天然没有有效会话（否则就不叫登录了），如果先走
            # ctx = self.resolve(headers) 就会被 401 拦掉，永远到不了 auth 路由。
            # 这正是 Agent C 实测发现的阻塞点（POST /api/auth/login 被 403 拦截）。
            #
            # dispatch_unauthenticated 只接管 POST /api/auth/login，其余返回 None，
            # 因此这一行的存在对既有全部路由是 no-op。
            # ------------------------------------------------------------------
            if self.auth_routes is not None:
                _pre = self.auth_routes.dispatch_unauthenticated(
                    method, pathname, query, body_bytes, headers=headers)
                if _pre is not None:
                    return _json(_pre[0], _pre[1])

            image_limit = self._image_request_limit(method, pathname)
            if image_limit is not None:
                from src.vision.troubleshoot_bridge import check_upload_size

                check_upload_size(len(body_bytes), image_limit)
                # Auth stays read-only for image intake, including rejected extracts.
                ctx = self.identity.resolve(headers, record_activity=False)
            else:
                ctx = self.resolve(headers)
            body: Dict[str, Any] = {}
            if body_bytes:
                try:
                    body = json.loads(body_bytes.decode("utf-8"))
                except Exception:
                    raise ContractError(FailCode.FAIL_SCHEMA, "request body is not valid JSON")
            if not isinstance(body, dict):
                raise ContractError(FailCode.FAIL_SCHEMA, "request body must be a JSON object")
            if self.memory is not None:
                memory = self.memory.dispatch(method, pathname, parts.query, ctx, body)
                if memory is not None:
                    status, response_headers, payload = _json(*memory)
                    response_headers["Cache-Control"] = "private, no-store"
                    return status, response_headers, payload
            self.reject_identity(body)

            # V2-D04：需要身份的认证路由（logout / me）。
            # 必须传 headers：logout 要拿到**原始 token** 才能把它撤销，
            # 而 ctx 里只有脱敏 hash（设计如此，避免明文 token 在业务层流转）。
            if self.auth_routes is not None:
                _ar = self.auth_routes.dispatch(
                    method, pathname, query, ctx, body, headers=headers)
                if _ar is not None:
                    return _json(_ar[0], _ar[1])

            learning = dispatch_learning(method, pathname, self.Session, ctx, body)
            if learning is not None:
                status, response_headers, payload = _json(*learning)
                response_headers["Cache-Control"] = "private, no-store"
                return status, response_headers, payload

            # 真实资产库：只读查询 + 教师复用导出。三元素返回是原始字节流
            # （图片 / 导出的 pptx），不包 JSON，否则前端 <img> 无法显示。
            lib = self.library.dispatch(method, pathname, query, ctx, body)
            if lib is not None:
                if len(lib) == 3 and lib[0] == "blob":
                    return 200, {"Content-Type": lib[1],
                                 "Content-Length": str(len(lib[2])),
                                 "Cache-Control": "no-store"}, lib[2]
                return _json(lib[0], lib[1])

            # 集成层：课程 RAG / 教学图片资产 / 任务书教案 PPT 生成 / 业务域服务。
            # 返回 None 表示交给下面的既有路由处理（如 /api/agent/turn）。
            practice = self.workbench.dispatch(method, pathname, query, ctx, body)
            if practice is None:
                practice = self.practice.dispatch(method, pathname, query, ctx, body)
            if practice is not None:
                status, response_headers, payload = _json(*practice)
                response_headers["Cache-Control"] = "private, no-store"
                return status, response_headers, payload
            if (method, pathname) == ("GET", "/api/booking/detail"):
                self.practice.authorized_booking(ctx, query.get("booking_id"))
            if (method, pathname) == ("GET", "/api/booking/list") and not ctx.is_teacher():
                raise ContractError(FailCode.FAIL_AUTHZ, "teacher booking list requires a teacher")
            if method == "POST" and pathname in ("/api/booking/approve", "/api/booking/start",
                    "/api/booking/end", "/api/booking/finish", "/api/booking/release", "/api/booking/cancel"):
                self.practice.authorized_booking(ctx, body.get("booking_id"))
            ext = self.extended.dispatch(method, pathname, query, ctx, body)
            if ext is not None:
                return _json(ext[0], ext[1])

            # V2-D01-TASK-LIFECYCLE：教师发布 / 学生领取与真实进度。
            # 两个 handler 都是「返回 None 表示不归我管」，与 extended 同形；
            # 任一模块尚未就绪时该行是 no-op，不影响既有路由。
            # V2-D03：教师工作台看板与批量核验。放在同一循环里是刻意的——它们的
            # 契约形态完全一致（返回 None = 不归我管），且都必须在既有 /api/*
            # 之前拿到自己的前缀（/api/teacher/dashboard/*、/api/teacher/reviews/*）。
            for _h in (self.teacher_tasks, self.student_tasks,
                       self.teacher_dashboard, self.teacher_reviews,
                       self.teacher_goal, self.management,
                       getattr(self, "teacher_ops", None),
                       getattr(self, "teacher_chatbi", None),
                       # T1：排障闭环与赛规巡检。同样「返回 None = 不归我管」，
                       # 因此挂进同一个循环不改变任何既有路由的匹配结果。
                       getattr(self, "troubleshoot", None),
                       getattr(self, "competition", None)):
                if _h is None:
                    continue
                _r = _h.dispatch(method, pathname, query, ctx, body)
                if _r is not None:
                    return _json(_r[0], _r[1])

            # --------------------------------------------------------------
            # V2-R22C5 / W4：8 条核心叶子路由交给 CoreHandlers。
            #
            # 顺序约束：仍然排在**所有前缀 handler 之后**、404 之前，
            # 与改造前的 if/elif 链完全一致（前缀 handler 一律先到先得）。
            #
            # 这 8 条都是全等匹配的叶子路由，不参与任何前缀竞争，
            # 因此"挪进 handler"不可能改变匹配结果 —— 这是选它们先拆的理由。
            # --------------------------------------------------------------
            core = self.core.dispatch(method, pathname, query, ctx, body)
            if core is not None:
                return core
            return _json(404, {"ok": False, "fail_code": "FAIL_NOT_FOUND",
                               "message": "no such route: " + method + " " + pathname})
        except ContractError as exc:
            return _err(exc)
        except Exception as exc:  # never leak a stack trace to the client
            return _json(500, {"ok": False, "fail_code": "FAIL_DB",
                               "message": "unexpected server error: " + type(exc).__name__})

    # ------------------------------------------------------------------
    # V2-R22C5 / W4：以下方法全部是**兼容入口**。
    #
    # 实现已平移到独立模块（不是复制）：
    #   _run_id / _task_version / _readonly / _runtime /
    #   _teacher_difficulties / _student_feedback   -> src/api/state_reader.py
    #   _agent_turn / _observe_for_turn / _vision_public -> src/api/agent_turn.py
    #
    # 为什么保留这些名字：pytest 与验收脚本直接调用它们（例如
    # tests/integration/test_r22c4_pg_harness.py 调 app._agent_turn(...)，
    # 拿的是三元组 (status, headers, bytes)）。删掉它们等于打断既有测试，
    # 与本轮"只改结构、不改接口"的目标相反。
    # ------------------------------------------------------------------
    def _run_id(self, ctx: TrustedContext) -> str:
        """兼容入口：转发到 CurrentState.run_id（同一实现）。"""
        return self.state.run_id(ctx)

    def _task_version(self, ctx: TrustedContext) -> str:
        """兼容入口：转发到 CurrentState.task_version（同一实现）。"""
        return self.state.task_version(ctx)

    def _runtime(self, ctx: TrustedContext) -> ToolRuntime:
        """兼容入口：转发到 CurrentState.runtime（同一实现）。"""
        return self.state.runtime(ctx)

    def _readonly(self, ctx: TrustedContext, tool: str, payload: Dict[str, Any]):
        """兼容入口：转发到 CurrentState.readonly（同一实现）。"""
        return self.state.readonly(ctx, tool, payload)

    def _teacher_difficulties(self, ctx: TrustedContext, class_id: str):
        """兼容入口：转发到 CurrentState.teacher_difficulties（同一实现）。"""
        return self.state.teacher_difficulties(ctx, class_id)

    def _student_feedback(self, ctx: TrustedContext):
        """兼容入口：转发到 CurrentState.student_feedback（同一实现）。"""
        return self.state.student_feedback(ctx)

    def recent_trace(self, limit: int = 10):
        """兼容入口：转发到 CurrentState.recent_trace（同一实现）。"""
        return self.state.recent_trace(limit)

    def _agent_turn(self, ctx: TrustedContext, body: Dict[str, Any]):
        """兼容入口：转发到 AgentTurnService.turn（同一实现）。"""
        return self.agent_turn.turn(ctx, body)

    def _observe_for_turn(self, body: Dict[str, Any]):
        """兼容入口：转发到 AgentTurnService._observe_for_turn（同一实现）。"""
        return self.agent_turn._observe_for_turn(body)

    @staticmethod
    def _vision_public(obs: Any) -> Optional[Dict[str, Any]]:
        """兼容入口：转发到 AgentTurnService._vision_public（同一实现）。"""
        return AgentTurnService._vision_public(obs)

    @staticmethod
    def _is_auth_endpoint(pathname: str) -> bool:
        """兼容入口：转发到 IdentityResolver._is_auth_endpoint（同一实现）。"""
        return IDENT.IdentityResolver._is_auth_endpoint(pathname)

def make_server(app: V2Application, host: str = "127.0.0.1", port: int = 0,
                *, connection_timeout: float = 30.0) -> ThreadingHTTPServer:
    """Serve HTTP with a bounded socket inactivity timeout.

    The timeout covers header/body reads and socket writes, not application
    execution or the total wall-clock duration of a request. Deploy behind a
    production gateway with absolute deadlines and bounded concurrency.
    """
    if not 0 < connection_timeout < float("inf"):
        raise ValueError("connection_timeout must be positive and finite")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = connection_timeout

        def _read_length(self, image_limit: Optional[int]) -> int:
            value = self.headers.get("Content-Length", "0").strip()
            # TO-DATA-01：JSON 接口此前完全不看长度，一个声明了任意
            # Content-Length 的请求就会让服务端按声明值读取并缓冲请求体。
            # 这里补两件事：非法/重复头一律 400，普通 JSON 加 2 MiB 上限。
            raw_lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding", []) or len(raw_lengths) > 1:
                raise ContractError(FailCode.FAIL_SCHEMA, "请求的 Content-Length 无效")
            if not value.isascii() or not value.isdecimal():
                raise ContractError(FailCode.FAIL_SCHEMA, "请求的 Content-Length 无效")
            if image_limit is None:
                digits = value.lstrip("0") or "0"
                if len(digits) > len(str(JSON_BODY_LIMIT)):
                    _reject_payload_too_large()
                length = int(digits)
                if length > JSON_BODY_LIMIT:
                    _reject_payload_too_large()
                return length

            from src.vision.troubleshoot_bridge import check_upload_size

            # Once leading zeros are removed, a longer decimal is already too large.
            digits = value.lstrip("0") or "0"
            if len(digits) > len(str(image_limit)):
                check_upload_size(image_limit + 1, image_limit)
            length = int(digits)
            check_upload_size(length, image_limit)
            return length

        def _serve(self):
            image_limit = app._image_request_limit(self.command, urlsplit(self.path).path)
            try:
                length = self._read_length(image_limit)
                raw = self.rfile.read(length) if length else b""
                if len(raw) != length:
                    raise ContractError(FailCode.FAIL_SCHEMA, "请求体不完整",
                                        detail={"reason_code": "incomplete_body"})
            except (socket.timeout, TimeoutError):
                self.close_connection = True
                status, headers, out = _json(408, {
                    "ok": False, "fail_code": FailCode.FAIL_TIMEOUT.value,
                    "message": "读取请求体超时",
                    "detail": {"reason_code": "request_body_timeout"},
                })
                headers.update(HS.security_headers())
                headers["Connection"] = "close"
            except ContractError as exc:
                # Invalid framing or an incomplete body must never reach dispatch.
                self.close_connection = True
                status, headers, out = _err(exc)
                headers.update(HS.security_headers())
                headers["Connection"] = "close"
            else:
                req_headers = dict(self.headers.items())
                # V2-D05 / R-1：把真实远端 IP 交给装配层做登录来源分桶，
                # 不信任客户端伪造的 X-Forwarded-For。
                req_headers["X-V2-Peer"] = (self.client_address[0]
                                            if self.client_address else "")
                status, headers, out = app.dispatch(self.command, self.path,
                                                    req_headers, raw)
            self.send_response(status)
            for k, v in headers.items():
                # Set-Cookie 可能是列表（登录一次下发两个 Cookie）。
                if isinstance(v, (list, tuple)):
                    for one in v:
                        self.send_header(k, one)
                else:
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(out)

        do_GET = _serve
        do_HEAD = _serve
        do_POST = _serve
        do_PUT = _serve

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)
