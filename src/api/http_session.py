# -*- coding: utf-8 -*-
"""V2-D05 / Agent C / R-2：浏览器会话、CSRF、CSP 与来源推导的集中实现。

为什么单独一个模块
------------------
app.py 的 dispatch()/resolve() 必须保持最小改动（Lead 公共契约约束）。
把 Cookie 解析、CSRF 双提交、CSP 头、来源 IP 归一化都放在这里，
app.py 只负责：取 token（Cookie 优先 / Header 兼容）、套安全头、把关 CSRF。

认证契约（详见 docs/specs/D-05-AUTH-CONTRACT.md）
------------------------------------------------
* 浏览器正式登录路径：POST /api/auth/login 成功时同时下发
  - Set-Cookie: v2_session=<token>; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=TTL
  - Set-Cookie: v2_csrf=<random>; Secure; SameSite=Strict; Path=/  （**非 HttpOnly**，供 JS 读）
  后续浏览器请求**只认 Cookie**，且所有非安全方法（POST/PUT/DELETE/PATCH）
  必须带 X-CSRF-Token 头，值与 v2_csrf Cookie 常量时间比较，不一致即 403。
  Cookie 路径绝不读取 X-Session-Token：浏览器无法用 Header 绕过 CSRF 校验。
* 非浏览器客户端（CLI / 自动化 / 旧 E2E / 服务间调用）路径：
  继续用 X-Session-Token，**不要求 CSRF**（自定义头跨站不会被浏览器自动携带，
  天然无 CSRF 面）。这类请求由「无 Cookie + 有 Header」识别。
* 两者不可任选其一绕过：一旦请求带了 v2_session Cookie，就进入浏览器路径，
  必须过 CSRF；带了 X-Session-Token 但没有 Cookie，走 Header 路径，
  不需要也不能用 Cookie 身份。没有第二个"两样都不查"的入口。
* demo 模式：浏览器 Cookie 路径关闭（demo 不提供密码登录，也不下发会话 Cookie），
  既有 1697 测试继续用 X-Session-Token，行为逐字不变。

XSS 防护
--------
1. 所有 HTML 响应加 CSP（含 nonce 的 script-src，禁 unsafe-inline/unsafe-eval）。
   本仓库页面是静态内联 <script>，因此 CSP 用**每响应随机 nonce** 注入到
   <script nonce="...">；这样即使有漏网的注入点，未带正确 nonce 的脚本也不执行。
2. 提供 html_escape()（对 & < > " ' 全转义），页面动态拼接 innerHTML 时必须调用。
3. 加 X-Content-Type-Options / X-Frame-Options / Referrer-Policy /
   Cache-Control: no-store（令牌响应绝不缓存）。
"""
from __future__ import annotations

import hmac
import secrets
from typing import Any, Dict, Mapping, Optional, Tuple

#: 会话 Cookie 名（HttpOnly，JS 读不到 -> XSS 偷不走 token）。
SESSION_COOKIE = "v2_session"
#: CSRF 双提交 Cookie 名（非 HttpOnly，JS 需读出后放进 X-CSRF-Token 头）。
CSRF_COOKIE = "v2_csrf"
#: CSRF 头名。
CSRF_HEADER = "x-csrf-token"
#: 兼容旧接口：非浏览器客户端继续用这个头携带 token。
HEADER_TOKEN = "x-session-token"

#: 安全响应头基线（所有响应都带）。
BASE_HEADERS: Dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

#: CSP 基线。script-src 用每响应 nonce 且**不含** unsafe-inline / unsafe-eval，
#: 这是阻断 XSS 的关键。style-src 保留 'unsafe-inline' 仅因为本仓库页面用内联
#: <style>（不执行脚本，无 XSS 面）；若 D-06 把样式外链化，应把它也去掉。
CSP_TEMPLATE = ("default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "connect-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'")

#: 需要 CSRF 校验的 HTTP 方法（安全方法不校验）。
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def parse_cookies(headers: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """从 Cookie 请求头解析出 name->value。大小写不敏感，忽略畸形片段。"""
    out: Dict[str, str] = {}
    if not headers:
        return out
    raw = ""
    for k, v in headers.items():
        if str(k).lower() == "cookie":
            raw = str(v or "")
            break
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        out[name.strip()] = value.strip()
    return out


def header_value(headers: Optional[Mapping[str, str]], name: str) -> str:
    """大小写不敏感取请求头值。"""
    if not headers:
        return ""
    lower = name.lower()
    for k, v in headers.items():
        if str(k).lower() == lower:
            return str(v or "").strip()
    return ""


def client_source(headers: Optional[Mapping[str, str]],
                  peer_ip: str = "",
                  trusted_proxy: bool = False) -> str:
    """R-1 用：推导登录来源（IP / 代理链首跳）。

    trusted_proxy=False（默认，单机 loopback / 直连）时**忽略**
    X-Forwarded-For / X-Real-IP —— 否则攻击者只要伪造一个头就能换来源桶，
    把 R-1 的分桶限流变成可随意重置的摆设。只有部署在受信任反代后面、
    且反代会覆盖（而非追加）该头时才设 True。
    """
    # 服务端注入的真实远端 IP（make_server 写入），优先级最高且不可伪造。
    peer = header_value(headers, "x-v2-peer") or str(peer_ip or "").strip()
    if trusted_proxy:
        fwd = header_value(headers, "x-forwarded-for")
        if fwd:
            return fwd.split(",", 1)[0].strip()
        real = header_value(headers, "x-real-ip")
        if real:
            return real
    return peer or "loopback"


def new_csrf_token() -> str:
    """生成一个 CSRF 双提交令牌（256 bit 随机）。"""
    return secrets.token_urlsafe(32)


def csrf_ok(headers: Optional[Mapping[str, str]]) -> bool:
    """双提交 CSRF 校验：v2_csrf Cookie 与 X-CSRF-Token 头常量时间相等。

    仅在**已经判定为浏览器 Cookie 路径**时调用（见 resolve_browser_token）。
    Header Token 路径不调用它 —— 那类请求本来就不带 Cookie，
    浏览器跨站表单也无法伪造自定义头。
    """
    cookies = parse_cookies(headers)
    cookie_val = cookies.get(CSRF_COOKIE, "")
    header_val = header_value(headers, CSRF_HEADER)
    if not cookie_val or not header_val:
        return False
    return hmac.compare_digest(cookie_val, header_val)


def resolve_browser_token(headers: Optional[Mapping[str, str]]) -> Tuple[str, bool]:
    """决定本次请求的 token 与是否走浏览器路径。

    返回 (token, is_browser)。
      * 有 v2_session Cookie -> is_browser=True，token 只取 Cookie；
        **忽略**任何 X-Session-Token，杜绝"带 Cookie 身份 + 用 Header 绕过 CSRF"。
      * 无 Cookie、有 X-Session-Token -> is_browser=False，token 取 Header。
      * 都没有 -> ("", False)。
    """
    cookies = parse_cookies(headers)
    cookie_token = cookies.get(SESSION_COOKIE, "")
    if cookie_token:
        return cookie_token, True
    header_token = header_value(headers, HEADER_TOKEN)
    if header_token:
        return header_token, False
    return "", False


def session_cookie(token: str, max_age: int, secure: bool = True) -> str:
    """登录成功：HttpOnly + Secure + SameSite=Strict 的会话 Cookie 头值。"""
    parts = [
        "%s=%s" % (SESSION_COOKIE, token),
        "Path=/",
        "HttpOnly",
        "SameSite=Strict",
        "Max-Age=%d" % int(max_age),
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def csrf_cookie(token: str, max_age: int, secure: bool = True) -> str:
    """登录成功：非 HttpOnly 的 CSRF Cookie（JS 要读它放进 X-CSRF-Token）。"""
    parts = [
        "%s=%s" % (CSRF_COOKIE, token),
        "Path=/",
        "SameSite=Strict",
        "Max-Age=%d" % int(max_age),
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_session_cookies(secure: bool = True) -> Tuple[str, str]:
    """登出：把两个 Cookie 立即过期（Max-Age=0）。"""
    extra = "; Secure" if secure else ""
    return (
        "%s=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0%s" % (SESSION_COOKIE, extra),
        "%s=; Path=/; SameSite=Strict; Max-Age=0%s" % (CSRF_COOKIE, extra),
    )


def new_nonce() -> str:
    """每响应随机的 CSP nonce（base64 url-safe）。"""
    return secrets.token_urlsafe(16)


def security_headers(nonce: str = "") -> Dict[str, str]:
    """所有响应统一带的安全头（含 CSP）。nonce 为空时用一次性随机值。"""
    n = nonce or new_nonce()
    h = dict(BASE_HEADERS)
    h["Content-Security-Policy"] = CSP_TEMPLATE.format(nonce=n)
    return h


def inject_nonce(html: str, nonce: str) -> str:
    """把 nonce 注入静态内联 <script> 标签，使 CSP 下脚本仍可执行。

    只替换不带 nonce 的 <script>（本仓库页面全部是内联脚本）。
    已是外部脚本或已带 nonce 的保持原样。返回 (html, nonce)。
    """
    return html.replace("<script>", '<script nonce="%s">' % nonce)


def html_escape(value: Any) -> str:
    """XSS 输出编码：对 & < > " ' 全转义。动态拼 innerHTML 必须用。"""
    s = "" if value is None else str(value)
    return (s.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;")
            .replace("'", "&#39;"))


__all__ = [
    "SESSION_COOKIE", "CSRF_COOKIE", "CSRF_HEADER", "HEADER_TOKEN",
    "BASE_HEADERS", "CSP_TEMPLATE", "UNSAFE_METHODS",
    "parse_cookies", "header_value", "client_source", "new_csrf_token",
    "csrf_ok", "resolve_browser_token", "session_cookie", "csrf_cookie",
    "clear_session_cookies", "new_nonce", "security_headers",
    "inject_nonce", "html_escape",
]
