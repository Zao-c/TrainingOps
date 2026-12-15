"""Transport regression tests: real sockets, no database or Agent calls."""
import http.client
import json
import socket
import threading

import pytest

from src.api.app import make_server


class RecordingApplication:
    def __init__(self):
        self.calls = []

    def _image_request_limit(self, method, pathname):
        return None

    def dispatch(self, method, path, headers, raw):
        self.calls.append((method, path, raw))
        return 200, {"Content-Length": "2"}, b"ok"


@pytest.fixture
def transport():
    app = RecordingApplication()
    server = make_server(app, "127.0.0.1", 0, connection_timeout=0.5)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server.server_address, app
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def _request(sock, header_lines, body=b""):
    sock.sendall(b"POST /test HTTP/1.1\r\nHost: localhost\r\n" +
                 header_lines + b"\r\n" + body)


def _response(sock):
    response = http.client.HTTPResponse(sock)
    response.begin()
    body = response.read()
    headers = dict(response.getheaders())
    status = response.status
    response.close()
    return status, headers, body


@pytest.mark.parametrize("headers", [
    b"Content-Length:\r\n",
    b"Content-Length:   \r\n",
    b"Transfer-Encoding:\r\nContent-Length: 0\r\n",
    b"Transfer-Encoding: chunked\r\n",
])
def test_rejects_invalid_framing_without_dispatch(transport, headers):
    address, app = transport
    with socket.create_connection(address, timeout=5) as sock:
        _request(sock, headers)
        status, response_headers, body = _response(sock)
        assert status == 400
        assert response_headers["Connection"] == "close"
        assert response_headers["Cache-Control"] == "no-store"
        assert json.loads(body)["fail_code"] == "FAIL_SCHEMA"
        assert sock.recv(1) == b""
    assert app.calls == []


def test_truncated_valid_json_never_reaches_dispatch(transport):
    address, app = transport
    with socket.create_connection(address, timeout=5) as sock:
        _request(sock, b"Content-Length: 10\r\n", b"{}")
        sock.shutdown(socket.SHUT_WR)
        status, headers, body = _response(sock)
        assert status == 400
        assert headers["Connection"] == "close"
        assert json.loads(body)["detail"]["reason_code"] == "incomplete_body"
    assert app.calls == []


def test_stalled_body_times_out_and_closes_connection(transport):
    address, app = transport
    with socket.create_connection(address, timeout=5) as sock:
        _request(sock, b"Content-Length: 10\r\n", b"{}")
        status, headers, body = _response(sock)
        assert status == 408
        assert headers["Connection"] == "close"
        assert json.loads(body)["fail_code"] == "FAIL_TIMEOUT"
        assert json.loads(body)["detail"]["reason_code"] == "request_body_timeout"
        assert sock.recv(1) == b""
    assert app.calls == []


@pytest.mark.parametrize("headers", [b"Content-Length: 0\r\n", b""])
def test_empty_request_is_compatible(transport, headers):
    address, app = transport
    with socket.create_connection(address, timeout=5) as sock:
        _request(sock, headers)
        assert _response(sock)[0] == 200
    assert app.calls == [("POST", "/test", b"")]


def test_complete_request_preserves_keep_alive(transport):
    address, app = transport
    with socket.create_connection(address, timeout=5) as sock:
        for body in (b"{}", b'{"a":1}'):
            _request(sock, b"Content-Length: " + str(len(body)).encode() + b"\r\n", body)
            status, _, payload = _response(sock)
            assert (status, payload) == (200, b"ok")
    assert app.calls == [("POST", "/test", b"{}"), ("POST", "/test", b'{"a":1}')]


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_rejects_invalid_socket_timeout(timeout):
    with pytest.raises(ValueError, match="positive and finite"):
        make_server(RecordingApplication(), connection_timeout=timeout)
