"""ASGI transport contract checks; include real V2Application auth and frontend."""
import asyncio
import threading
import socket
import time

import httpx
import uvicorn

import pytest
from fastapi.testclient import TestClient

from src.api.app import JSON_BODY_LIMIT, V2Application
from src.api.asgi import create_asgi_app
from tests.sqlite_integration.test_d05_r2_session import make_user, PASSWORD


class RecordingApplication:
    def __init__(self):
        self.calls = []

    def _image_request_limit(self, method, path):
        return 8 if path == "/image" else None

    def dispatch(self, method, path, headers, body):
        self.calls.append((method, path, headers, body, threading.get_ident()))
        return 200, {"Content-Length": "2", "Set-Cookie": ["a=1", "b=2"]}, b"ok"


def _run(app, headers, messages, *, path="/test", method="POST", timeout=1):
    async def invoke():
        result = []
        iterator = iter(messages)

        async def receive():
            return next(iterator)

        async def send(message):
            result.append(message)

        scope = {"type": "http", "method": method, "path": path,
                 "raw_path": path.encode("ascii"), "query_string": b"a=%2F",
                 "root_path": "", "headers": headers, "client": ("127.0.0.9", 123),
                 "server": ("localhost", 80), "scheme": "http", "http_version": "1.1"}
        await create_asgi_app(app, body_timeout=timeout)(scope, receive, send)
        return result
    return asyncio.run(invoke())


@pytest.mark.parametrize("headers,messages,path,status", [
    ([(b"content-length", b"")], [], "/test", 400),
    ([(b"content-length", b"2"), (b"content-length", b"2")], [], "/test", 400),
    ([(b"transfer-encoding", b"")], [], "/test", 400),
    ([(b"content-length", str(JSON_BODY_LIMIT + 1).encode())], [], "/test", 413),
    ([(b"content-length", b"9")], [], "/image", 413),
    ([(b"content-length", b"3")], [{"type": "http.request", "body": b"{}"}], "/test", 400),
    ([(b"content-length", b"1")], [{"type": "http.request", "body": b"{}"}], "/test", 400),
    ([], [{"type": "http.request", "body": b"{}"}], "/test", 400),
    ([(b"x-session-token", b"a"), (b"x-session-token", b"b")], [], "/test", 400),
])
def test_invalid_transport_never_dispatches(headers, messages, path, status):
    app = RecordingApplication()
    result = _run(app, headers, messages, path=path)
    assert result[0]["status"] == status
    assert (b"connection", b"close") in result[0]["headers"]
    assert (b"cache-control", b"no-store") in result[0]["headers"]
    assert app.calls == []


def test_raw_path_query_split_cookies_and_peer_are_preserved():
    app = RecordingApplication()
    result = _run(app, [(b"content-length", b"2"), (b"cookie", b"a=1"),
                        (b"cookie", b"b=2"), (b"x-v2-peer", b"forged")],
                  [{"type": "http.request", "body": b"{", "more_body": True},
                   {"type": "http.request", "body": b"}"}], path="/test%2Fraw")
    method, path, headers, body, worker = app.calls[0]
    assert (method, path, body) == ("POST", "/test%2Fraw?a=%2F", b"{}")
    assert headers["cookie"] == "a=1; b=2"
    assert headers["X-V2-Peer"] == "127.0.0.9"
    assert "x-v2-peer" not in headers
    assert worker != threading.get_ident()
    assert [v for k, v in result[0]["headers"] if k == b"set-cookie"] == [b"a=1", b"b=2"]


def test_head_retains_length_and_has_no_body():
    app = RecordingApplication()
    result = _run(app, [], [{"type": "http.request", "body": b""}], method="HEAD")
    assert result[0]["status"] == 200
    assert (b"content-length", b"2") in result[0]["headers"]
    assert result[1]["body"] == b""


def test_disconnect_does_not_dispatch():
    app = RecordingApplication()
    assert _run(app, [(b"content-length", b"2")], [{"type": "http.disconnect"}]) == []
    assert app.calls == []


def test_body_deadline_does_not_dispatch():
    app = RecordingApplication()

    async def invoke():
        async def receive():
            await asyncio.sleep(60)

        messages = []

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": "POST", "path": "/test",
                 "raw_path": b"/test", "root_path": "", "headers": [(b"content-length", b"2")],
                 "query_string": b"", "scheme": "http", "client": ("localhost", 1),
                 "server": ("localhost", 80), "http_version": "1.1"}
        await create_asgi_app(app, body_timeout=0.01)(scope, receive, send)
        return messages

    assert asyncio.run(invoke())[0]["status"] == 408
    assert app.calls == []


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_timeout(timeout):
    with pytest.raises(ValueError):
        create_asgi_app(RecordingApplication(), body_timeout=timeout)


def test_real_application_health_frontend_and_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    monkeypatch.delenv("V2_ENV", raising=False)
    app = V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"), rag_source="none")
    make_user(app.Session)
    with TestClient(create_asgi_app(app), base_url="https://testserver") as client:
        for path in ("/healthz", "/readyz", "/api/auth/me", "/app/learn"):
            direct_status, direct_headers, _ = app.dispatch("GET", path, {}, b"")
            response = client.get(path)
            assert response.status_code == direct_status
            assert response.headers["cache-control"] == direct_headers["Cache-Control"]
            assert response.headers["x-content-type-options"] == "nosniff"
        login = client.post("/api/auth/login", json={"username": "teacher1", "password": PASSWORD})
        assert login.status_code == 200
        assert len(login.headers.get_list("set-cookie")) == 2
        assert client.get("/api/auth/me").status_code == 200
        token = login.json()["token"]
        csrf = client.cookies.get("v2_csrf")
        assert csrf
        # A header token must not bypass CSRF when a browser cookie is present.
        assert client.post("/api/agent/turn", json={"mode": "start", "thread_id": "TH-ASGI",
                                                   "message": "hi"},
                           headers={"X-Session-Token": token}).status_code == 403
        assert client.get("/api/auth/me").status_code == 200
        logout = client.post("/api/auth/logout", json={}, headers={"X-CSRF-Token": csrf})
        assert logout.status_code == 200
        assert len(logout.headers.get_list("set-cookie")) == 2
        assert client.get("/api/auth/me").status_code == 401

def test_real_uvicorn_tcp_smoke():
    app = RecordingApplication()
    config = uvicorn.Config(create_asgi_app(app), log_level="warning", proxy_headers=False)
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                response = client.post("/test?a=%2F", content=b"{}", headers={"X-V2-Peer": "forged"})
                assert response.status_code == 200
                assert response.content == b"ok"
                assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]
            assert app.calls[0][1] == "/test?a=%2F"
            assert app.calls[0][2]["X-V2-Peer"] == "127.0.0.1"
            assert app.calls[0][3] == b"{}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
        assert not thread.is_alive()
