"""Offline checks for the loopback benchmark. No database or FastAPI required."""
import asyncio

import httpx
import pytest

from scripts.bench_pg_concurrency import Actor, Call, Reply, Tier, latency_breakdown, send


ACTOR = Actor("synthetic", 1, "test-only")
BOOK = Call("预约", "/booking", ACTOR)


def rows(*replies):
    tier = Tier(50, list(replies), 1.0, {}, {})
    return [tuple(cell.strip() for cell in row.strip("|").split("|"))
            for row in latency_breakdown(tier)]


def test_latency_groups_distinguish_conflicts_and_unexpected_responses():
    conflict = {"detail": {"reason_code": "resource_conflict"}}
    read = Call("课件", "/course", ACTOR)
    result = rows(
        Reply(BOOK, 200, 100, {}, 1, 90),
        Reply(BOOK, 400, 2, conflict, 0, 1),
        Reply(BOOK, 409, 4, conflict, 1, 2),
        Reply(BOOK, 400, 12, {}, 1, 9),
        Reply(read, 400, 3, conflict, 0, 1),
        Reply(BOOK, 0, 30000, {}),
    )
    assert len(result) == 5
    assert ("50", "预约", "预期冲突", "2", "2.0", "4.0", "2", "1.0", "2.0") in result
    assert ("50", "预约", "HTTP 200", "1", "100.0", "100.0", "1", "1.0", "90.0") in result
    assert ("50", "预约", "传输异常", "1", "30000.0", "30000.0", "0", "—", "—") in result
    assert {row[1] for row in result if row[2] == "HTTP 400"} == {"预约", "课件"}


def test_missing_timing_only_excludes_server_sample():
    result = rows(Reply(BOOK, 200, 100, {}, 1, 90), Reply(BOOK, 200, 200, {}, 0, None))
    assert result == [("50", "预约", "HTTP 200", "2", "100.0", "200.0", "1", "1.0", "90.0")]


@pytest.mark.parametrize("value, expected", [
    ("1.25", 1.25), ("0", 0), ("NaN", None), ("inf", None), ("-1", None), ("bad", None),
])
def test_send_reads_only_finite_nonnegative_timings(value, expected):
    async def request():
        def handle(_request):
            return httpx.Response(200, headers={"X-Bench-Dispatch-Ms": value}, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle),
                                     base_url="http://localhost") as client:
            return await send(client, BOOK)

    reply = asyncio.run(request())
    assert reply.dispatch_ms == expected
    assert reply.queue_ms is None
    assert reply.data == {"ok": True}


def test_trace_uses_first_send_event_and_partitions_elapsed_time(monkeypatch):
    from types import SimpleNamespace
    from scripts import bench_pg_concurrency

    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(bench_pg_concurrency, "time", SimpleNamespace(perf_counter=lambda: clock.now))

    async def handle(request):
        trace = request.extensions["trace"]
        await trace("connection.connect_tcp.started", {})
        clock.now = 1.125
        await trace("http11.send_request_headers.started", {})
        clock.now = 1.250
        await trace("http11.send_request_headers.started", {})
        clock.now = 1.5
        return httpx.Response(200, json={"ok": True})

    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle),
                                     base_url="http://localhost") as client:
            return await send(client, BOOK)

    reply = asyncio.run(request())
    assert (reply.before_send_ms, reply.response_ms) == (125, 375)
    assert reply.before_send_ms + reply.response_ms == pytest.approx(reply.ms)


def test_untraced_transport_does_not_invent_measurements():
    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)),
                                     base_url="http://localhost") as client:
            return await send(client, BOOK)

    reply = asyncio.run(request())
    assert reply.status == 500
    assert reply.before_send_ms is None and reply.response_ms is None
