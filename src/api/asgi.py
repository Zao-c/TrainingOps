"""ASGI compatibility transport for the existing synchronous application.

Authentication, authorization, route matching, and business transactions remain
owned by V2Application.dispatch. One worker-thread invocation per request keeps
its thread-local request context and pending Set-Cookie headers together.
"""
from __future__ import annotations

import asyncio
import math
from typing import Optional
from urllib.parse import quote, urlsplit

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from src.api import http_session as HS
from src.api.app import JSON_BODY_LIMIT, V2Application, _err, _json, _reject_payload_too_large
from src.contracts import ContractError, FailCode

METHODS = frozenset({"GET", "HEAD", "POST", "PUT"})


def _schema(message, reason):
    return ContractError(FailCode.FAIL_SCHEMA, message, detail={"reason_code": reason})


def _check_size(length, image_limit):
    if image_limit is None:
        if length > JSON_BODY_LIMIT:
            _reject_payload_too_large()
    else:
        from src.vision.troubleshoot_bridge import check_upload_size
        check_upload_size(length, image_limit)


def _request_headers(scope, image_limit):
    """Validate framing before buffering; merge split Cookie fields as RFC 9113 permits."""
    grouped = {}
    for name, value in scope.get("headers", []):
        grouped.setdefault(name.decode("latin-1").lower(), []).append(value.decode("latin-1"))

    lengths = grouped.get("content-length", [])
    if "transfer-encoding" in grouped or len(lengths) > 1:
        raise _schema("请求的 Content-Length 无效", "invalid_framing")
    declared = None
    if lengths:
        value = lengths[0].strip()
        if not value.isascii() or not value.isdecimal():
            raise _schema("请求的 Content-Length 无效", "invalid_framing")
        digits = value.lstrip("0") or "0"
        limit = JSON_BODY_LIMIT if image_limit is None else image_limit
        if len(digits) > len(str(limit)):
            _check_size(limit + 1, image_limit)
        declared = int(digits)
        _check_size(declared, image_limit)

    for name in ("x-session-token", "x-csrf-token", "authorization"):
        if len(grouped.get(name, [])) > 1:
            raise _schema("请求包含重复身份头", "duplicate_auth_header")
    headers = {name: ("; " if name == "cookie" else ", ").join(values)
               for name, values in grouped.items() if name != "x-v2-peer"}
    # Uvicorn proxy-header rewriting is disabled at our entrypoint. The peer
    # is supplied by the server, never by an inbound X-V2-Peer header.
    client = scope.get("client")
    headers["X-V2-Peer"] = str(client[0]) if client else ""
    return headers, declared


async def _read_body(receive, declared, image_limit):
    data = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        if message["type"] != "http.request":
            raise _schema("请求体无效", "invalid_body")
        chunk = message.get("body", b"")
        size = len(data) + len(chunk)
        _check_size(size, image_limit)
        if size > (declared if declared is not None else 0):
            raise _schema("请求体长度不匹配", "invalid_body_length")
        data.extend(chunk)
        if not message.get("more_body", False):
            break
    if declared is not None and len(data) != declared:
        raise _schema("请求体不完整", "incomplete_body")
    return bytes(data)


async def _send_response(send, method, response, *, transport_error=False):
    status, headers, body = response
    headers = dict(headers)
    if transport_error:
        headers.update(HS.security_headers())
        headers["Connection"] = "close"
    raw_headers = []
    for name, value in headers.items():
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            raw_headers.append((name.lower().encode("ascii"), str(item).encode("latin-1")))
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": b"" if method == "HEAD" else body})


class DispatchAdapter:
    """Raw ASGI child mounted in FastAPI to avoid framework re-parsing legacy routes."""

    def __init__(self, application: V2Application, body_timeout: float):
        self.application = application
        self.body_timeout = body_timeout

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        method = scope["method"]
        if method not in METHODS:
            await _send_response(send, method, _json(501, {
                "ok": False, "fail_code": FailCode.FAIL_SCHEMA.value,
                "message": "unsupported HTTP method", "detail": {},
            }), transport_error=True)
            return
        raw = scope.get("raw_path")
        path = raw.decode("ascii") if raw is not None else quote(scope["path"], safe="/")
        query = scope.get("query_string", b"")
        if query:
            path += "?" + query.decode("ascii")
        image_limit = self.application._image_request_limit(method, urlsplit(path).path)
        try:
            headers, declared = _request_headers(scope, image_limit)
            body = await asyncio.wait_for(_read_body(receive, declared, image_limit),
                                          timeout=self.body_timeout)
        except asyncio.TimeoutError:
            await _send_response(send, method, _json(408, {
                "ok": False, "fail_code": FailCode.FAIL_TIMEOUT.value,
                "message": "读取请求体超时",
                "detail": {"reason_code": "request_body_timeout"},
            }), transport_error=True)
            return
        except ContractError as exc:
            await _send_response(send, method, _err(exc), transport_error=True)
            return
        if body is None:  # Client disconnected before a complete request.
            return
        response = await run_in_threadpool(self.application.dispatch, method, path, headers, body)
        await _send_response(send, method, response)


def create_asgi_app(application: V2Application, *, body_timeout: float = 30.0) -> FastAPI:
    """Build a single-process ASGI app; legacy routes have no generated schema yet."""
    if not math.isfinite(body_timeout) or body_timeout <= 0:
        raise ValueError("body_timeout must be positive and finite")
    app = FastAPI(title="TrainingOps", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/", DispatchAdapter(application, body_timeout))
    return app


def serve_asgi(application: V2Application, *, host: str, port: int) -> None:
    """Opt-in production-framework entrypoint; one process until shared state is audited."""
    import uvicorn

    uvicorn.run(create_asgi_app(application), host=host, port=port,
                workers=1, proxy_headers=False, limit_concurrency=128,
                timeout_keep_alive=5, access_log=False, server_header=False)
