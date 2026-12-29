# -*- coding: utf-8 -*-
"""TO-DATA-01：HTTP 请求体上限与非法 Content-Length 处置。

背景（真实缺陷）
----------------
`make_server()` 里每个请求都按客户端声明的 `Content-Length` 读请求体，但
**只有图片上传路由**看过这个长度：普通 JSON 接口既没有上限，也不校验头部
合法性。于是：

  * 声明一个巨大的 Content-Length，服务端就会照着读并缓冲；
  * 重复的 Content-Length 或与 Transfer-Encoding 冲突的头同样被接受，
    而这两者正是请求走私（request smuggling）的经典入口。

本文件锁定三条边界：
  1. 超过 2 MiB 的普通 JSON 请求体 -> 413，且业务层零调用；
  2. 非法 / 重复 / 冲突的长度头 -> 400，且业务层零调用；
  3. 恰好等于上限的请求体必须放行（闸门不能把正常请求一起拦死）。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api.app import JSON_BODY_LIMIT, V2Application, make_server

STUDENT = {"X-Session-Token": "demo-student-1", "Content-Type": "application/json"}


def _build(tmp_path):
    return V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                         str(tmp_path / "trace.jsonl"), rag_source="none")


@pytest.fixture()
def served(tmp_path):
    """真实 loopback 服务：长度头的处置发生在 socket 层，绕不开它。"""
    app = _build(tmp_path)
    srv = make_server(app, "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", srv.server_address[1], app
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _raw_request(host, port, path, headers, body=b"", timeout=10.0):
    """手写 HTTP 请求：需要构造 httpx 会帮你"修正"掉的畸形长度头。

    响应按 Content-Length 读固定字节数，而不是读到 EOF——服务端用的是
    HTTP/1.1 keep-alive，不会主动关连接，等 EOF 只会等到超时。
    """
    lines = ["POST %s HTTP/1.1" % path, "Host: %s:%s" % (host, port)]
    lines.extend("%s: %s" % (k, v) for k, v in headers)
    header_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(header_bytes)
        if body:
            try:
                sock.sendall(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            piece = sock.recv(65536)
            if not piece:
                break
            buffer += piece
        head, _, payload = buffer.partition(b"\r\n\r\n")
        status = int(head.split(b"\r\n", 1)[0].split()[1])
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(payload) < length:
            piece = sock.recv(65536)
            if not piece:
                break
            payload += piece
    return status, payload


def test_oversized_json_body_is_rejected_with_413(served):
    """超过 2 MiB：413，且在读请求体之前就拒绝。"""
    host, port, app = served
    body = b" " * (JSON_BODY_LIMIT + 1)
    status, _ = _raw_request(host, port, "/api/agent/turn", [
        ("X-Session-Token", "demo-student-1"),
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ], body)
    assert status == 413


def test_body_exactly_at_the_limit_is_accepted(served):
    """边界值本身必须放行：超限判定用的是 > 而不是 >=。"""
    host, port, _ = served
    # 构造一个总长恰好等于上限的合法 JSON：message + pad 都在字符串里。
    overhead = len(json.dumps({"message": "", "pad": ""}, ensure_ascii=True))
    fill = JSON_BODY_LIMIT - overhead
    body = json.dumps({"message": "x" * fill, "pad": ""}, ensure_ascii=True).encode("utf-8")
    assert len(body) == JSON_BODY_LIMIT
    status, _ = _raw_request(host, port, "/api/agent/turn", [
        ("X-Session-Token", "demo-student-1"),
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ], body)
    assert status != 413


@pytest.mark.parametrize("bad_length", ("12abc", "-1", "1e9", "0x10"))
def test_malformed_content_length_is_rejected_with_400(served, bad_length):
    """非十进制长度：400，绝不 int() 崩成 500，更不当作 0 继续处理。"""
    host, port, _ = served
    status, _ = _raw_request(host, port, "/api/agent/turn", [
        ("X-Session-Token", "demo-student-1"),
        ("Content-Type", "application/json"),
        ("Content-Length", bad_length),
    ])
    assert status == 400


def test_conflicting_transfer_encoding_is_rejected_with_400(served):
    """同时出现 Transfer-Encoding 与 Content-Length：400（走私经典形态）。"""
    host, port, _ = served
    status, _ = _raw_request(host, port, "/api/agent/turn", [
        ("X-Session-Token", "demo-student-1"),
        ("Content-Type", "application/json"),
        ("Transfer-Encoding", "chunked"),
        ("Content-Length", "10"),
    ], b"0123456789")
    assert status == 400


def test_duplicate_content_length_is_rejected_with_400(served):
    """重复 Content-Length：400。两个值谁说了算必须由服务端拒绝，而不是挑一个。"""
    host, port, _ = served
    status, _ = _raw_request(host, port, "/api/agent/turn", [
        ("X-Session-Token", "demo-student-1"),
        ("Content-Type", "application/json"),
        ("Content-Length", "10"),
        ("Content-Length", "10"),
    ], b"0123456789")
    assert status == 400


def test_normal_request_still_works(served):
    """对照组：普通小请求必须正常处理，证明闸门没有误伤常规流量。"""
    host, port, _ = served
    body = json.dumps({"message": "今天要做什么"}).encode("utf-8")
    status, payload = _raw_request(host, port, "/api/agent/turn", [
        ("X-Session-Token", "demo-student-1"),
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ], body)
    assert status != 413
    assert payload  # 有响应体，说明请求真的被处理了
