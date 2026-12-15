"""Exercise the two HTTP load generators against a disposable loopback server."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from scripts.bench_pg_concurrency import Actor, Call, generate_load


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("X-Bench-Queue-Ms", "0.5")
        self.send_header("X-Bench-Dispatch-Ms", "1")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


@pytest.mark.parametrize("mode", ["inline", "process"])
def test_load_client_preserves_all_calls_and_timings(mode):
    actor = Actor("synthetic", 1, "test-only")
    calls = [Call("进度", f"/progress/{i}", actor) for i in range(7)]
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            replies, elapsed = asyncio.run(generate_load(base, calls, 3, mode))
        finally:
            server.shutdown()
            thread.join()

    assert elapsed > 0
    assert sorted(r.call.path for r in replies) == [c.path for c in calls]
    for reply in replies:
        assert reply.status == 200 and reply.data == {"ok": True}
        assert (reply.queue_ms, reply.dispatch_ms) == (0.5, 1)
        assert reply.before_send_ms + reply.response_ms == pytest.approx(reply.ms)
