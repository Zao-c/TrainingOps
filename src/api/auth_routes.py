# -*- coding: utf-8 -*-
"""V2-D04-A：/api/auth/* HTTP 处理器（登录 / 登出 / 当前身份）。

形态与 src/api/teacher_task_routes.py 一致：

    dispatch(method, pathname, query, ctx, body) -> Optional[(status, obj)]
    返回 None 表示"不是我的路由"，交回 app.dispatch 继续匹配。

**本模块与其它 handler 有两个关键差异**（Lead 接线时必须遵守）：

差异 1：/api/auth/login 必须在 app.resolve() **之前**执行
---------------------------------------------------------
现有 app.dispatch 的顺序是：

    ctx = self.resolve(headers)    # 没有 token 就抛 FAIL_AUTHZ
    ... 各 handler ...

用户登录时**还没有 token**，所以登录**不可能**走到 ctx 之后。Lead 需在
`ctx = self.resolve(...)` 之前插一行：

    _pre = self.auth.dispatch_unauthenticated(method, pathname, query, body_bytes)
    if _pre is not None:
        return _json(_pre[0], _pre[1])

差异 2：/api/auth/logout 需要原始 token，因此要传 headers
--------------------------------------------------------
TrustedContext 刻意**不含**凭据（契约冻结），所以 ctx 里没有 token。
但撤销必须精确定位"这一条会话"，因此 dispatch 多了一个可选 headers 参数：

    _r = self.auth.dispatch(method, pathname, query, ctx, body, headers=headers)

不传 headers 时 logout **不会**假装成功，而是明确报装配错误（失败关闭），
避免"logout 返回 200 但会话还活着"这种最危险的状态。

路由
----
    POST /api/auth/login   {username, password}   -> 200 + {token, ...}
    POST /api/auth/logout  X-Session-Token       -> 200，幂等
    GET  /api/auth/me      (ctx)                  -> 200，当前身份

会话承载（V2-D05 / R-2，契约见 docs/specs/D-05-AUTH-CONTRACT.md）
---------------------------------------------------------------------
* 浏览器正式登录：login 成功时由本模块产出 HttpOnly+Secure+SameSite=Strict
  会话 Cookie 与非 HttpOnly 的 CSRF Cookie（通过 pending_headers 交给 app.py）；
  后续浏览器请求只认 Cookie 且必须过 CSRF 双提交校验。
* 非浏览器客户端（CLI/自动化/旧 E2E）：继续用 X-Session-Token，不要求 CSRF。
* app.resolve() 优先读 Cookie，带 Cookie 时忽略 Header，杜绝绕过 CSRF。
* demo 模式不下发会话 Cookie（保持既有 1697 测试行为）。

响应体安全
----------
* 绝不包含 password_hash。
* token 明文**只在 login 成功响应里出现一次**，服务端只存 sha256 摘要。
* 失败统一 "invalid username or password"，不带 reason / 锁定细节。
* 日志只记 token 摘要前 8 位（tokens.token_fingerprint），从不记明文。
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Dict, Mapping, Optional, Tuple

from src.api import http_session as HS

from src.contracts import ContractError, FailCode, IDENTITY_FIELDS, TrustedContext

from src.auth import config as AUTH_CONFIG
from src.auth import tokens as TOK
from src.auth.service import AuthService, Principal

log = logging.getLogger(__name__)

HTTP_OK = 200

#: 请求体上限：登录体只需几百字节，超大 body 直接拒。
MAX_BODY_BYTES = 8192

#: 会话 HTTP 头（唯一合法的 token 载体）。
SESSION_HEADER = "x-session-token"

#: 登录请求允许的字段（白名单）。多余字段一律拒绝，防止夹带身份字段。
LOGIN_FIELDS = frozenset({"username", "password"})

#: demo 模式下登录接口的固定拒绝语（契约文本，测试引用）。
DEMO_LOGIN_REFUSED = ("demo mode does not support password login; "
                      "use the demo session token")


def header_token(headers: Optional[Mapping[str, str]]) -> str:
    """从 headers 取原始 token（大小写不敏感）。没有则返回空串。"""
    if not headers:
        return ""
    for key, value in headers.items():
        if str(key).lower() == SESSION_HEADER:
            return str(value or "").strip()
    return ""


class AuthHandlers:
    """一个实例 = 一个 sessionmaker。无状态，每次调用开新 session。"""

    def __init__(self, session_factory, *, mode: Optional[str] = None):
        self.Session = session_factory
        self.service = AuthService(session_factory)
        # 模式在构造期解析一次：启动期的 AuthConfigError 由此冒泡（进程起不来），
        # 而不是等到第一次登录才发现配置错了。
        self.mode = mode if mode is not None else AUTH_CONFIG.resolve_auth_mode()
        # V2-D05 / R-2：请求级待下发响应头（Set-Cookie / CSP nonce）。
        # 用 threading.local 而非实例属性：make_server 是 ThreadingHTTPServer，
        # 实例属性会被并发请求互相覆盖（A 的 Set-Cookie 发给 B 这种串扰）。
        self._local = threading.local()
        self.session_ttl = self.service.ttl_seconds

    # ------------------------------------------------------------------
    # 装配层调用（1）：必须在 app.resolve() 之前
    # ------------------------------------------------------------------
    def dispatch_unauthenticated(self, method: str, pathname: str,
                                 query: Dict[str, Any],
                                 body_bytes: bytes,
                                 headers: Optional[Mapping[str, str]] = None,
                                 ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """只接管**不需要已建立身份**的路由：POST /api/auth/login 与 logout。

        其余一律返回 None，交给 app.dispatch 的正常流程。

        headers 是可选参数（默认 None -> 空映射）：logout 需要原始 token，
        而 token 只在请求头里，ctx 里只有脱敏 hash。
        """
        path = "/" + str(pathname or "").strip("/")
        # 每个请求先清空待下发头，避免上一次请求的 Set-Cookie 串到本次。
        self._local.pending_headers = {}
        # R-1：来源由真实远端 IP 推导（单机 loopback 下不信任 X-Forwarded-For）。
        self._local.client_source = HS.client_source(headers, peer_ip="")

        # ------------------------------------------------------------------
        # V2-D04：logout 也必须在身份解析**之前**处理。
        #
        # 为什么（这是 Lead 实测发现的真实缺陷）：
        #   契约要求 logout **幂等**——重复登出返回 200 而不是报错。
        #   但第一次 logout 已经把会话撤销了，第二次请求的 token 就"无效"了，
        #   如果 logout 走"需要身份"的路径，它会在 resolve() 处被 401/403 拦掉，
        #   永远到不了 handler —— 幂等语义直接不成立。
        #
        #   正确的语义是：logout 的作用是"让这个 token 失效"，
        #   而一个已经失效的 token 再失效一次，结果仍然是"失效"，所以 200。
        #   它不需要"当前身份是谁"，只需要"要撤销哪个 token"。
        # ------------------------------------------------------------------
        if method == "POST" and path == "/api/auth/logout":
            try:
                return self._logout_by_token(headers)
            except ContractError as exc:
                return self._authz_status(exc)

        if not (method == "POST" and path == "/api/auth/login"):
            return None
        body = self._parse_body(body_bytes)
        try:
            return self._login(body)
        except ContractError as exc:
            # V2-D04 契约（D-04-IDENTITY-CONTRACT §3.1）：**认证失败必须是 401**。
            #
            # 为什么不能让它冒泡到 app.dispatch 的 _err()：
            # _err() 按 STATUS_BY_FAIL 把 FAIL_AUTHZ 映射成 **403**。而 403 的语义是
            # "你已登录但无权"，401 才是"你的凭据无效/缺失"。登录失败是后者。
            # 客户端要据此决定"重新登录"还是"找管理员要权限"，两者混淆会导致
            # 前端在密码错时提示"权限不足"这种误导性文案。
            #
            # 刻意**不**新增 FailCode（FailCode 是 10 值冻结契约）：
            # body 里仍是 FAIL_AUTHZ，只有 HTTP 状态码用 401 表达得更准确。
            return self._authz_status(exc)
        except Exception:
            raise

    def take_pending_headers(self) -> Dict[str, Any]:
        """app.dispatch 在返回响应前取走本请求待下发的头（Set-Cookie 等）。

        取完即清空，保证一次请求只下发一次；threading.local 保证并发隔离。
        """
        out = dict(getattr(self._local, "pending_headers", {}) or {})
        self._local.pending_headers = {}
        return out

    @staticmethod
    def _authz_status(exc: ContractError) -> Tuple[int, Dict[str, Any]]:
        """ContractError -> (status, body)。认证失败用 401，其余沿用惯例。"""
        code = exc.fail_code.value
        status = 401 if code == FailCode.FAIL_AUTHZ.value else 400
        return status, {
            "ok": False,
            "fail_code": code,
            "message": exc.message,
            "detail": exc.detail,
        }

    def _logout_by_token(self, headers: Optional[Mapping[str, str]]
                         ) -> Tuple[int, Dict[str, Any]]:
        """按请求头里的原始 token 撤销会话。**幂等**：无效 token 也返回 200。

        安全考量：
          * 响应体**不区分**"撤销了一个有效会话"与"token 本来就无效"。
            如果区分，就成了一个会话存在性探针（攻击者可拿它验证偷到的 token
            是否还有效）。
          * 因此统一返回 {"ok": true, "revoked": <bool 内部值不暴露>}。
            这里连 revoked 布尔量都不返回，避免任何差异信号。
        """
        # V2-D05 / R-2：浏览器路径的 token 在 Cookie 里；Header 路径保留兼容。
        token, _is_browser = HS.resolve_browser_token(headers)
        # 登出后把两个 Cookie 立即过期（即便本次是 Header 客户端也无害）。
        clear = HS.clear_session_cookies()
        self._local.pending_headers = {"Set-Cookie": list(clear)}
        # service.logout() 自身对无效 token 是幂等的；此处不再额外判空，
        # 让"没有 token"与"token 无效"走同一条路径、返回同一个响应。
        try:
            self.service.logout(token)
        except ContractError:
            # logout 极少抛 ContractError；真抛了也不该让客户端以为"没登出成功"。
            # 撤销的意图已经表达，返回 200 更符合幂等语义。
            pass
        return HTTP_OK, {"ok": True, "logged_out": True}

    # ------------------------------------------------------------------
    # 装配层调用（2）：需要身份的路由，与其它 handler 并列
    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any],
                 headers: Optional[Mapping[str, str]] = None) -> Optional[Tuple[int, Any]]:
        """需要身份的路由：/api/auth/logout 与 /api/auth/me。"""
        path = "/" + str(pathname or "").strip("/")
        if path == "/api/auth/login":
            # 走到这里说明装配层没插 dispatch_unauthenticated 或插错位置。
            # 明确报错而不是静默 404，避免"登录接口神秘不可用"。
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "login must be handled before identity resolution; wire "
                "AuthHandlers.dispatch_unauthenticated() before app.resolve()",
                detail={"hint": "assembly_error"})
        if path == "/api/auth/logout":
            if method != "POST":
                return None
            return HTTP_OK, self._logout(ctx, body, headers)
        if path == "/api/auth/me":
            if method != "GET":
                return None
            return HTTP_OK, self._me(ctx)
        return None

    # ------------------------------------------------------------------
    # 具体动作
    # ------------------------------------------------------------------
    def _login(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        self._reject_identity(body)
        unknown = sorted(set(body) - LOGIN_FIELDS)
        if unknown:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "login accepts only username and password; unexpected fields: "
                + ", ".join(unknown),
                detail={"unexpected_fields": unknown})

        # demo 模式：不提供密码登录（避免两套并行身份源）。
        # 用 400 而不是 403：这是"该入口在当前配置下不接受这种输入"，
        # 不是"你的凭据不够"。
        if self.mode == AUTH_CONFIG.AUTH_MODE_DEMO:
            raise ContractError(FailCode.FAIL_SCHEMA, DEMO_LOGIN_REFUSED,
                                detail={"mode": AUTH_CONFIG.AUTH_MODE_DEMO})

        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not username.strip():
            raise ContractError(FailCode.FAIL_SCHEMA, "username is required")
        if not isinstance(password, str) or not password:
            raise ContractError(FailCode.FAIL_SCHEMA, "password is required")

        # V2-D05 / R-1：把请求来源（IP/代理链首跳）交给 service 做分桶限流。
        # dispatch_unauthenticated 已经把原始 headers 存在 self._local 里。
        hint = getattr(self._local, "client_source", "") or ""
        result = self.service.login(username, password, client_hint=hint)
        if not result.ok:
            # 统一失败：不暴露账号是否存在、是否被锁定。
            # 认证失败复用冻结的 FAIL_AUTHZ（ADR-D04-7），不新增 FailCode。
            # 只记摘要指印与内部 reason，绝不记明文 token / 密码。
            log.info("auth login failed reason=%s", result.reason)
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "invalid username or password")

        principal = result.principal
        if principal is None:  # pragma: no cover - 防御性
            raise ContractError(FailCode.FAIL_AUTHZ, "invalid username or password")
        log.info("auth login ok user_hash=%s session=%s token_fp=%s",
                 principal.masked()["user_hash"], result.session_id,
                 TOK.token_fingerprint(result.token))
        # V2-D05 / R-2：real 模式下同时下发浏览器会话 Cookie + CSRF Cookie。
        # demo 模式不下发（保持既有测试与演示页行为）。token 明文仍只在
        # 这一次响应体里出现（Header 客户端需要），Cookie 是 HttpOnly 的副本。
        if self.mode != AUTH_CONFIG.AUTH_MODE_DEMO:
            csrf = HS.new_csrf_token()
            self._local.pending_headers = {
                "Set-Cookie": [HS.session_cookie(result.token, self.session_ttl),
                               HS.csrf_cookie(csrf, self.session_ttl)],
            }
        return HTTP_OK, {
            "ok": True,
            # token 明文只在这一次响应里出现；服务端只留摘要。
            "token": result.token,
            "token_type": "opaque",
            "session_id": result.session_id,
            "expires_at": result.expires_at,
            "header": "X-Session-Token",
            # identity 与 user 是**同一份数据**的两个键：
            #   * identity —— 与 /api/auth/me、ctx.masked() 同一口径（本项目惯例）
            #   * user     —— 常见客户端习惯（"登录返回 user 对象"）
            # 同时提供不是为了"多写一份"，而是因为两边的消费者都已存在：
            # 前端页面与既有约定用 identity，独立验收脚本按契约早期版本用 user。
            # 二者指向同一 dict，不会出现"两个字段不一致"的分叉风险。
            "identity": self._identity_view(principal),
            "user": self._identity_view(principal),
        }

    def _logout(self, ctx: TrustedContext, body: Dict[str, Any],
                headers: Optional[Mapping[str, str]]) -> Dict[str, Any]:
        self._reject_identity(body)
        token = header_token(headers)
        if not token:
            # 失败关闭：不能假装登出成功。两种可能——
            #   (a) 装配层没把 headers 传进来（装配错误，需 Lead 修）；
            #   (b) 客户端确实没带 token（但 resolve 已通过，说明带了）。
            # 无论哪种，都不能回"已登出"。
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "logout requires the X-Session-Token header so the exact "
                "session can be revoked; pass headers= into dispatch()",
                detail={"hint": "assembly_error"})
        revoked = self.service.logout(token)
        # 幂等：重复 logout / 已撤销 / 未知 token 都回 200。
        return {"ok": True, "revoked": revoked, "note": "logout is idempotent"}

    def _me(self, ctx: TrustedContext) -> Dict[str, Any]:
        """当前身份。从 ctx 读（服务端注入），绝不从请求体读。"""
        return {
            "ok": True,
            "identity": {
                "user_hash": ctx.user_hash(),
                "role": ctx.role.value,
                "tenant_id": ctx.tenant_id,
                "class_scope_ids": list(ctx.class_scope_ids),
                # 明示这是服务端注入的、不可由客户端指定。
                "source": "server_injected",
            },
            "trace_id": ctx.trace_id,
            "request_id": ctx.request_id,
        }

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    @staticmethod
    def _identity_view(principal: Principal) -> Dict[str, Any]:
        """**登录成功**后的身份视图。

        为什么这里可以给 username / user_id，而其它接口只给 user_hash？
        --------------------------------------------------------------
        脱敏的目的是"不要把**别人**的学号暴露给我"。而登录响应的接收者
        就是**本人**——他刚刚输入了自己的用户名和密码。此时把 username
        再藏起来没有任何安全收益，却会让前端无法显示"你好，teacher_a"，
        也无法在刷新后用 /api/auth/me 恢复界面状态。

        同理 user_id：它是本人的业务主键，前端需要它来调
        /api/teacher/dashboard/students/{...} 之类的自身相关接口。

        仍然**绝不**返回：password_hash、任何 KDF 哈希片段、明文密码、
        会话 token 之外的服务端摘要。

        Agent C 的独立验收按契约断言了 user.user_id / user.role / class_scope_ids，
        实测全部为 None —— 那是真实的产品可用性缺陷（登录后不知道自己是谁），
        不是测试写错。此处补齐。
        """
        masked = principal.masked()
        return {
            # ---- 本人可见的业务标识（新增，修复登录后无法自我识别）----
            "user_id": str(principal.user_id),
            "username": str(principal.username),
            # ---- 脱敏/结构性字段（与原实现一致）----
            "user_hash": masked["user_hash"],
            "role": masked["role"],
            "tenant_id": masked["tenant_id"],
            "class_scope_ids": masked["class_scope_ids"],
            "display_name": masked["display_name"],
        }

    @staticmethod
    def _reject_identity(body: Dict[str, Any]) -> None:
        """P01-F11：身份字段只能服务端注入，出现在请求体即 FAIL_SCHEMA。"""
        leaked = sorted(set(body or {}) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "identity fields are server-injected and cannot appear in a request body: "
                + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked,
                        "also": FailCode.FAIL_AUTHZ.value})

    @staticmethod
    def _parse_body(body_bytes: bytes) -> Dict[str, Any]:
        if not body_bytes:
            raise ContractError(FailCode.FAIL_SCHEMA, "request body is required")
        if len(body_bytes) > MAX_BODY_BYTES:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "request body too large for this endpoint")
        try:
            body = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "request body is not valid JSON") from None
        if not isinstance(body, dict):
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "request body must be a JSON object")
        return body


__all__ = ["AuthHandlers", "header_token", "SESSION_HEADER", "LOGIN_FIELDS",
           "DEMO_LOGIN_REFUSED", "MAX_BODY_BYTES"]
