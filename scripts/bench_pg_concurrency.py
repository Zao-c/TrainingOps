"""A5 loopback HTTP benchmark (Python 3.9+, PostgreSQL 16.9)."""
import argparse
import asyncio
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import json
import math
import multiprocessing
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.persistence.factory import normalize_pg_url

TIERS = (50, 100)
STUDENTS = 382
GROUPS = 8
SEEDS = 50
DAY = date(2030, 1, 7)
TENANT = "A5-TENANT"
COURSE = "A5-ROBOT"
CREATE = "/api/booking/resource_create"
APPROVE = "/api/booking/approve"
TICKETS = "/api/teacher/ops/tickets"
CONFLICT = {"预约": "resource_conflict", "审批": "booking_not_pending"}


@dataclass(frozen=True)
class Actor:
    user: str
    group: int
    token: str = field(repr=False)


@dataclass(frozen=True)
class Call:
    kind: str
    path: str
    actor: Actor
    body: dict = None
    params: dict = None


@dataclass(frozen=True)
class Reply:
    call: Call
    status: int
    ms: float
    data: dict
    queue_ms: float = None
    dispatch_ms: float = None
    before_send_ms: float = None
    response_ms: float = None

    @property
    def reason(self):
        return (self.data.get("detail") or {}).get("reason_code", "")

    @property
    def conflict(self):
        return (self.call.kind in CONFLICT and self.status in (400, 409)
                and self.reason == CONFLICT[self.call.kind])


def class_id(group):
    return f"A5-CLASS-{group}"


def equipment(group):
    return f"A5-PENDANT-{group}"


def plain(url):
    uri = url.set(drivername="postgresql").render_as_string(hide_password=False)
    # SQLAlchemy encodes query spaces as "+" while libpq expects "%20".
    base, marker, query = uri.partition("?")
    return base + marker + query.replace("+", "%20")


@contextmanager
def local_pg(bin_dir, work):
    """Optionally bootstrap a disposable native 16.9 cluster on loopback."""
    suffix = ".exe" if os.name == "nt" else ""
    binaries = {name: bin_dir / (name + suffix) for name in ("initdb", "postgres", "pg_ctl")}
    version = subprocess.check_output([binaries["postgres"], "--version"], text=True).strip()
    if version.split()[-1] != "16.9":
        raise ValueError(f"Expected PostgreSQL 16.9 binaries, found {version}.")
    data = work / "pgdata"
    subprocess.run([binaries["initdb"], "-D", data, "-U", "postgres", "-A", "trust",
                    "--encoding=UTF8", "--locale=C"], check=True, stdout=subprocess.DEVNULL)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    dsn = f"postgresql://postgres@127.0.0.1:{port}/"
    with (work / "pg.log").open("w+b") as log:
        process = subprocess.Popen([binaries["postgres"], "-D", data, "-p", str(port),
                                    "-c", "listen_addresses=127.0.0.1"],
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 20
            while True:
                try:
                    with psycopg.connect(dsn + "postgres", autocommit=True, connect_timeout=2) as conn:
                        conn.execute("CREATE DATABASE a5_bench")
                    break
                except psycopg.OperationalError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        raise RuntimeError(log.read().decode(errors="replace"))
                    time.sleep(0.1)
            yield dsn + "a5_bench"
        finally:
            if process.poll() is None:
                try:
                    subprocess.run([binaries["pg_ctl"], "-D", data, "-m", "fast", "-w", "-t", "10",
                                    "stop"], stdout=subprocess.DEVNULL, timeout=15, check=True)
                finally:
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=10)


@contextmanager
def isolated_schemas(dsn):
    url = make_url(normalize_pg_url(dsn))
    if url.drivername != "postgresql+psycopg" or url.host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("Use a loopback PostgreSQL URL in A5_PG_DSN or --pg-dsn.")
    if not url.database or not url.database.startswith("a5_bench"):
        raise ValueError("Use a dedicated local database named a5_bench or a5_bench_*.")
    prefix = "a5_" + uuid4().hex[:12]
    with psycopg.connect(plain(url), autocommit=True, connect_timeout=5) as conn:
        version, number, db, local = conn.execute(
            "SELECT version(), current_setting('server_version_num'), current_database(), "
            "inet_server_addr() <<= '127.0.0.0/8'::inet OR inet_server_addr() = '::1'::inet"
        ).fetchone()
        if int(number) != 160009 or db != url.database or not local:
            raise ValueError(f"Expected PostgreSQL 16.9 and the requested database. Got {version}, {db}.")
        if not conn.execute("SELECT pg_try_advisory_lock(518469)").fetchone()[0]:
            raise RuntimeError("Another A5 benchmark is using this database.")
        schemas = []
        try:
            for domain in ("core", "biz"):
                schema = f"{prefix}_{domain}"
                conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
                schemas.append(schema)
            options = url.query.get("options", "")
            yield [url.update_query_dict({
                "options": f"{options} -c search_path={schema}".strip(),
                "application_name": prefix,
            }) for schema in schemas], version, prefix
        finally:
            for schema in reversed(schemas):
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def seed(app):
    from src.auth.models import UserRow
    from src.auth.service import AuthService
    from src.business.models import EquipmentRow, RepairTicketRow
    from src.persistence.models import (
        CourseGrantRow, EnrollmentRow, MaterialRefRow, PublishedTaskRow,
        TaskClaimRow, TrainingRunRow,
    )
    from src.shared.timeutil import now_iso_utc

    now = now_iso_utc()
    students = [(f"A5-S-{i:03d}", i % GROUPS) for i in range(STUDENTS)]
    teachers = [(f"A5-T-{i}", i) for i in range(GROUPS)]
    accounts = {}
    with app.Session.begin() as session:
        for role, people in (("student", students), ("teacher", teachers)):
            for user, group in people:
                account = UserRow(user_id=user, username=user.lower(), password_hash="",
                                  role=role, tenant_id=TENANT, created_at=now)
                accounts[user] = account
                session.add_all([account, EnrollmentRow(
                    user_id=user, class_id=class_id(group), role=role, tenant_id=TENANT)])
        for user, group in students:
            identity = dict(user_id=user, tenant_id=TENANT, class_id=class_id(group),
                            task_version_id=f"A5-TV-{group}", published_task_id=f"A5-PT-{group}",
                            training_run_id=f"RUN-{user}")
            session.add_all([TrainingRunRow(**identity), TaskClaimRow(
                **identity, claim_id=f"CLAIM-{user}", operation_id=f"CLAIM-OP-{user}",
                claimed_at=now)])
        for teacher, group in teachers:
            evidence = f"A5-EV-{group}"
            session.add_all([
                PublishedTaskRow(class_id=class_id(group), task_version_id=f"A5-TV-{group}",
                                 published_task_id=f"A5-PT-{group}", goal="机械臂示教轨迹规划",
                                 course_code=COURSE, tenant_id=TENANT, created_by=teacher,
                                 material_refs_json=json.dumps([evidence])),
                MaterialRefRow(evidence_id=evidence, task_version_id=f"A5-TV-{group}",
                               summary="示教器轨迹规划", locator="bench/page-1", authorized=1),
                CourseGrantRow(class_id=class_id(group), course_code=COURSE,
                               grant_id=f"A5-G-{group}", operation_id=f"A5-GRANT-{group}",
                               granted_by=teacher, granted_at=now, created_at=now),
            ])
    with app.extended.Session.begin() as session:
        for teacher, group in teachers:
            session.add_all([
                EquipmentRow(equipment_id=equipment(group), class_id=class_id(group),
                             name="机械臂示教器", status="available"),
                RepairTicketRow(ticket_id=f"A5-TICKET-{group}", equipment_id=equipment(group),
                                reporter_user_id=teacher, description="历史工单", status="closed",
                                created_at=now),
            ])
    auth = AuthService(app.Session)

    def actors(people):
        return [Actor(user, group, auth.issue_session(accounts[user]).token)
                for user, group in people]

    return actors(students), actors(teachers)


def fastapi_app(app, executor):
    from fastapi import FastAPI, Request, Response

    api = FastAPI(openapi_url=None)

    @api.api_route("/api/{path:path}", methods=["GET", "POST"])
    async def dispatch(request: Request):
        headers = dict(request.headers)
        headers["X-V2-Peer"] = request.client.host
        query = request.url.query
        raw_path = request.url.path + (f"?{query}" if query else "")
        method, body = request.method, await request.body()

        def measured_dispatch():
            started = time.perf_counter()
            result = app.dispatch(method, raw_path, headers, body)
            finished = time.perf_counter()
            return result, (started - submitted) * 1000, (finished - started) * 1000

        loop = asyncio.get_running_loop()
        submitted = time.perf_counter()
        result, queue_ms, dispatch_ms = await loop.run_in_executor(executor, measured_dispatch)
        status, outgoing, payload = result
        response = Response(payload, status_code=status)
        response.headers["X-Bench-Queue-Ms"] = str(queue_ms)
        response.headers["X-Bench-Dispatch-Ms"] = str(dispatch_ms)
        for name, values in outgoing.items():
            if name.lower() == "content-length":
                continue
            for value in values if isinstance(values, (tuple, list)) else (values,):
                response.headers.append(name, value)
        return response

    return api


def booking(actor, operation, day, start="09:00", end="10:00"):
    return Call("预约", CREATE, actor, {
        "operation_id": operation, "resource_id": equipment(actor.group),
        "date": day.isoformat(), "start": start, "end": end,
    })


def header_ms(response, name):
    try:
        value = float(response.headers[name])
    except (KeyError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


async def send(client, call):
    sent = None

    async def trace(event, info):
        nonlocal sent
        if event == "http11.send_request_headers.started" and sent is None:
            sent = time.perf_counter()

    start = time.perf_counter()
    try:
        response = await client.request("POST" if call.body else "GET", call.path,
                                        headers={"X-Session-Token": call.actor.token},
                                        json=call.body, params=call.params, extensions={"trace": trace})
        end = time.perf_counter()
        elapsed = (end - start) * 1000
        try:
            data = response.json()
        except ValueError:
            data = {}
        return Reply(call, response.status_code, elapsed, data if isinstance(data, dict) else {},
                     header_ms(response, "X-Bench-Queue-Ms"), header_ms(response, "X-Bench-Dispatch-Ms"),
                     (sent - start) * 1000 if sent is not None else None,
                     (end - sent) * 1000 if sent is not None else None)
    except httpx.RequestError as error:
        return Reply(call, 0, (time.perf_counter() - start) * 1000,
                     {"message": type(error).__name__})


async def workload(client, students, teachers, concurrency):
    rng = random.Random(5)
    shuffled = rng.sample(students, len(students))
    hot_day = DAY + timedelta(days=10 * TIERS.index(concurrency))
    fixtures = []
    calls = []
    for i in range(SEEDS):
        student = students[i]
        setup = booking(student, f"A5-{concurrency}-seed-{i}",
                        hot_day + timedelta(days=1 + i // GROUPS))
        reply = await send(client, setup)
        if reply.status != 200 or not reply.data.get("result", {}).get("created"):
            raise RuntimeError(f"Approval fixture failed: HTTP {reply.status} {reply.data}")
        fixtures.append(reply)
        booking_id = reply.data["result"]["record_id"]
        batch = [
            Call("审批", APPROVE, teachers[student.group],
                 {"booking_id": booking_id, "decision": decision})
            for decision in ("approved", "rejected")
        ]
        for j in range(8):
            index = i * 8 + j
            actor = shuffled[index % STUDENTS]
            interval = ("09:00", "10:00") if (index // 2) % 2 else ("09:30", "10:30")
            batch.append(booking(actor, f"A5-{concurrency}-hot-{index}", hot_day, *interval))
            if j < 4:
                batch.append(Call("课件", "/api/materials", actor, params={"q": "轨迹规划"}))
            else:
                batch.append(Call("进度", "/api/progress", actor))
        for j in range(2):
            teacher = teachers[(i + j) % GROUPS]
            batch.append(Call("工单", TICKETS, teacher, params={"class_id": class_id(teacher.group)}))
        rng.shuffle(batch)
        calls.extend(batch)
    return calls, fixtures


def deadlocks(conn):
    return conn.execute(
        "SELECT deadlocks, stats_reset FROM pg_stat_database WHERE datname = current_database()"
    ).fetchone()


def valid_read(reply):
    data, actor = reply.data, reply.call.actor
    if not data.get("ok"):
        return False
    if reply.call.kind == "课件":
        return [item["evidence_id"] for item in data.get("data", {}).get("evidences", [])] == [
            f"A5-EV-{actor.group}"]
    if reply.call.kind == "进度":
        return data.get("data", {}).get("training_run_id") == f"RUN-{actor.user}"
    tickets = data.get("repair_tickets", {})
    return (tickets.get("count") == 1 and
            [item["ticket_id"] for item in tickets.get("items", [])] == [f"A5-TICKET-{actor.group}"])


def audit(conn, replies, fixtures, baseline, before):
    """Compare submitted operations and HTTP receipts with independent SQL rows."""
    creates = [r for r in replies if r.call.kind == "预约"]
    decisions = defaultdict(list)
    unexpected = []
    for reply in replies:
        if reply.call.kind == "审批":
            decisions[reply.call.body["booking_id"]].append(reply)
        if not (reply.conflict or (reply.status == 200 and
                (reply.call.kind in CONFLICT or valid_read(reply)))):
            unexpected.append(reply)

    op_ids = [r.call.body["operation_id"] for r in creates + fixtures]
    rows = conn.execute("""
        SELECT operation_id, booking_id, status, approver_user_id, student_user_id,
               class_id, equipment_id, booking_date, start_min, end_min
          FROM bookings WHERE id > %s OR operation_id = ANY(%s)
    """, (baseline[0], op_ids)).fetchall()
    by_op = {row[0]: row[1:] for row in rows}
    audits = conn.execute("""
        SELECT operation_id, record_id, action FROM audit_bookings
         WHERE id > %s OR operation_id = ANY(%s) OR record_id = ANY(%s)
    """, (baseline[1], op_ids + [f"DECIDE-{key}" for key in decisions],
          [row[1] for row in rows])).fetchall()
    actual = Counter(audits)
    expected = Counter()
    dirty = len(set(by_op).difference(op_ids))
    winners = {}
    for reply in creates + fixtures:
        call = reply.call
        op = call.body["operation_id"]
        row = by_op.get(op)
        if reply.status != 200:
            dirty += row is not None
            continue
        receipt = reply.data.get("result", {})
        record_id = receipt.get("record_id")
        expected[op, record_id, "CREATE_BOOKING_PENDING"] += 1
        start, end = (int(h) * 60 + int(m) for h, m in
                      (call.body[k].split(":") for k in ("start", "end")))
        actor = call.actor
        fields = (actor.user, class_id(actor.group), equipment(actor.group),
                  call.body["date"], start, end)
        hot = "-hot-" in op
        dirty += (receipt.get("created") is not True or receipt.get("operation_id") != op
                  or receipt.get("status") != "pending" or row is None
                  or (row[0], row[3:]) != (record_id, fields)
                  or (hot and row[1:3] != ("pending", "")))
        if hot:
            winners[record_id] = call.body["resource_id"]
    dirty += sum(r.conflict and winners.get(r.data["detail"].get("conflict_with"))
                 != r.call.body["resource_id"] for r in creates)

    matched = 0
    decision_counts = Counter()
    for fixture in fixtures:
        booking_id = fixture.data["result"]["record_id"]
        accepted = [r for r in decisions[booking_id] if r.status == 200]
        refused = [r for r in decisions[booking_id] if r.conflict]
        if len(accepted) != 1:
            continue
        winner = accepted[0]
        decision = winner.call.body["decision"]
        op = f"DECIDE-{booking_id}"
        key = op, booking_id, "APPROVE_BOOKING" if decision == "approved" else "REJECT_BOOKING"
        expected[key] += 1
        receipt = winner.data.get("result", {})
        row = by_op.get(fixture.call.body["operation_id"])
        consistent = (row is not None and row[:3] == (booking_id, decision, winner.call.actor.user)
                      and receipt.get("record_id") == booking_id and receipt.get("operation_id") == op
                      and receipt.get("status") == decision and receipt.get("created") is True
                      and actual[key] == 1)
        matched += (consistent and len(refused) == 1
                    and refused[0].data["detail"].get("current_status") == decision)
        dirty += not consistent
        decision_counts[decision] += consistent
    dirty += sum((actual - expected).values()) + sum((expected - actual).values())

    overlap = conn.execute("""
        SELECT count(*) FROM bookings a JOIN bookings b
          ON a.id < b.id AND a.equipment_id = b.equipment_id
         AND a.booking_date = b.booking_date
         AND a.start_min < b.end_min AND b.start_min < a.end_min
         WHERE a.status IN ('pending','approved','in_use','completed')
           AND b.status IN ('pending','approved','in_use','completed')
    """).fetchone()[0]
    after = deadlocks(conn)
    delta = after[0] - before[0] if after[1] == before[1] else None
    example = next((r for r in creates if r.conflict), None)
    capacity = Counter(winners.values()) == Counter(equipment(i) for i in range(GROUPS))
    sql_passed = overlap == dirty == delta == 0 and matched == SEEDS and capacity
    return dict(overlap=overlap, dirty=dirty, deadlocks=delta, matched=matched,
                decisions=decision_counts, winners=len(winners), unexpected=unexpected,
                example=example, sql_passed=sql_passed, passed=sql_passed and not unexpected)


@dataclass
class Tier:
    concurrency: int
    replies: list
    seconds: float
    audit: dict
    peaks: dict


def sample_db(dsn, stop, pools):
    peaks = Counter()
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        while not stop.is_set():
            rows = conn.execute("""
                SELECT wait_event_type, wait_event, count(*) FROM pg_stat_activity
                 WHERE datname = current_database() AND pid <> pg_backend_pid()
                   AND state = 'active'
                 GROUP BY wait_event_type, wait_event
            """).fetchall()
            peaks["active"] = max(peaks["active"], sum(count for _, _, count in rows))
            for domain, pool in pools.items():
                label = domain + "_connections_in_use"
                peaks[label] = max(peaks[label], pool.checkedout())
            for category, event, count in rows:
                if category == "Lock":
                    peaks[event] = max(peaks[event], count)
            stop.wait(0.05)
    return dict(peaks)


async def measure(base, calls, concurrency):
    """Start the timer inside the load generator, excluding spawn and IPC."""
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(base_url=base, limits=limits, timeout=30, trust_env=False) as client:
        queue = iter(calls)

        async def worker():
            return [await send(client, call) for call in queue]

        started = time.perf_counter()
        chunks = await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.perf_counter() - started
    return [reply for chunk in chunks for reply in chunk], elapsed


def measure_in_child(base, calls, concurrency):
    return asyncio.run(measure(base, calls, concurrency))


async def generate_load(base, calls, concurrency, client_mode):
    if client_mode == "inline":
        return await measure(base, calls, concurrency)
    # Never fork a running Uvicorn thread or inherit live database connections.
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=1, mp_context=context) as pool:
        return await asyncio.get_running_loop().run_in_executor(
            pool, measure_in_child, base, calls, concurrency)


async def run_tier(base, app, conn, dsn, students, teachers, concurrency, client_mode):
    baseline = conn.execute("""
        SELECT (SELECT coalesce(max(id), 0) FROM bookings),
               (SELECT coalesce(max(id), 0) FROM audit_bookings)
    """).fetchone()
    # Both modes start with a fresh pool, independent of the setup requests.
    async with httpx.AsyncClient(base_url=base, timeout=30, trust_env=False) as client:
        calls, fixtures = await workload(client, students, teachers, concurrency)
    before = deadlocks(conn)
    stop = threading.Event()
    pools = {"core": app.engine.pool, "business": app.extended.bus_engine.pool}
    sample = asyncio.create_task(asyncio.to_thread(sample_db, dsn, stop, pools))
    try:
        replies, elapsed = await generate_load(base, calls, concurrency, client_mode)
    finally:
        stop.set()
        peaks = await sample
    # Disconnected backends flush their database statistics, including deadlocks.
    app.engine.dispose()
    app.extended.bus_engine.dispose()
    deadline = time.monotonic() + 5
    while conn.execute("""
        SELECT EXISTS (SELECT 1 FROM pg_stat_activity
         WHERE datname = current_database() AND pid <> pg_backend_pid()
           AND application_name = current_setting('application_name'))
    """).fetchone()[0]:
        if time.monotonic() >= deadline:
            raise RuntimeError("PostgreSQL benchmark backends did not close before the audit.")
        await asyncio.sleep(0.05)
    result = audit(conn, replies, fixtures, baseline, before)
    statuses = Counter(reply.status for reply in replies)
    print(f"{concurrency}: {len(replies)} requests in {elapsed:.2f}s {dict(statuses)}, "
          f"SQL {'PASS' if result['sql_passed'] else 'FAIL'}, "
          f"unexpected={len(result['unexpected'])}", flush=True)
    return Tier(concurrency, replies, elapsed, result, peaks)


async def benchmark(urls, work, client_mode):
    try:
        import uvicorn
        import fastapi  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Install fastapi==0.115.14 and uvicorn==0.34.3 in the benchmark venv.") from exc
    from src.api.app import V2Application

    os.environ.update(V2_AUTH_MODE="real", V2_ENV="test", V2_DEMO_DATA="0",
                      V2_AUTHZ_SEED="0", V2_PG_CKPT_DSN="",
                      V2_PG_CORE_DSN=urls[0].render_as_string(hide_password=False),
                      V2_PG_BIZ_DSN=urls[1].render_as_string(hide_password=False))
    app = V2Application(str(work / "unused.db"), str(work / "checkpoint.db"),
                        str(work / "trace.jsonl"), rag_source="none", enable_memory=False)
    try:
        students, teachers = seed(app)
        with socket.socket() as listener, ThreadPoolExecutor(max_workers=max(TIERS)) as executor:
            listener.bind(("127.0.0.1", 0))
            listener.listen(256)
            base = f"http://127.0.0.1:{listener.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(fastapi_app(app, executor),
                                                  access_log=False, log_level="warning",
                                                  timeout_keep_alive=60))
            serving = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            serving.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not serving.is_alive() or time.monotonic() >= deadline:
                        raise RuntimeError("FastAPI did not start.")
                    await asyncio.sleep(0.01)
                async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
                    health = (await client.get("/api/health")).json()["persistence"]
                    if any(health[domain]["backend"] != "postgresql" for domain in ("core", "business")):
                        raise RuntimeError("FastAPI is not using PostgreSQL for both domains.")
                with psycopg.connect(plain(urls[1]), autocommit=True) as conn:
                    return [await run_tier(base, app, conn, plain(urls[1]), students, teachers, tier, client_mode)
                            for tier in TIERS]
            finally:
                server.should_exit = True
                serving.join(timeout=15)
                if serving.is_alive():
                    raise RuntimeError("FastAPI did not stop after the audit.")
    finally:
        app.engine.dispose()
        app.extended.bus_engine.dispose()


def percentile(replies, probability, field_name="ms"):
    latency = sorted(getattr(reply, field_name) for reply in replies)
    return latency[math.ceil(len(latency) * probability) - 1]


def latency_breakdown(tier):
    groups = defaultdict(list)
    for reply in tier.replies:
        if reply.conflict:
            outcome = "预期冲突"
        elif reply.status == 0:
            outcome = "传输异常"
        else:
            outcome = f"HTTP {reply.status}"
        groups[reply.call.kind, outcome].append(reply)

    for (kind, outcome), group in sorted(groups.items()):
        timed = [r for r in group if r.queue_ms is not None and r.dispatch_ms is not None]
        queue = f"{percentile(timed, 0.95, 'queue_ms'):.1f}" if timed else "—"
        dispatch = f"{percentile(timed, 0.95, 'dispatch_ms'):.1f}" if timed else "—"
        yield (f"| {tier.concurrency} | {kind} | {outcome} | {len(group)} | "
               f"{percentile(group, 0.50):.1f} | {percentile(group, 0.95):.1f} | "
               f"{len(timed)} | {queue} | {dispatch} |")


def report(tiers, version, run_id, client_mode):
    lines = [
        "# A5 · PostgreSQL 百人潮汐抢槽实测", "",
        f"- {datetime.now().astimezone():%Y-%m-%d %H:%M %z} · {version} · {run_id}",
        f"- 发压模式 `{client_mode}`，每档新建 HTTP 客户端。进程启动和结果回传不计入耗时。",
        "- 8 班 382 个独立学生会话，每班一台示教器。每档 400 笔预约覆盖全部学生，"
        "同时争抢 09:00–10:00 和 09:30–10:30 两种重叠时段。"
        "设备按现有班级权限分配，每班内部争同一台设备。",
        "- 每档另有 200 次课件检索、200 次个人进度查询、100 次审批和 100 次工单查询。"
        "每笔待审批预约收到相反的两个决定，两档使用独立日期。",
        "- FastAPI/Uvicorn 与压测客户端各用独立事件循环，通过回环 TCP 调用原 V2Application.dispatch。"
        "核心域和业务域都用 PostgreSQL。审批造数和 SQL 审计排除在计时外。", "",
        "| 并发 | 请求 | 秒 | QPS | P50 ms | P95 ms | P99 ms | HTTP 200 | HTTP 400 冲突 | HTTP 409 | 其他 HTTP/传输 | 5xx |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for tier in tiers:
        n = len(tier.replies)
        p50, p95, p99 = (percentile(tier.replies, q) for q in (0.50, 0.95, 0.99))
        statuses = Counter(r.status for r in tier.replies)
        conflicts = sum(r.status == 400 and r.conflict for r in tier.replies)
        errors = sum(count for code, count in statuses.items() if 500 <= code < 600)
        other = n - statuses[200] - conflicts - statuses[409] - errors
        lines.append(f"| {tier.concurrency} | {n} | {tier.seconds:.3f} | {n / tier.seconds:.2f} "
                     f"| {p50:.1f} | {p95:.1f} | {p99:.1f} | {statuses[200]} | {conflicts} "
                     f"| {statuses[409]} | {other} | {errors} ({errors / n:.2%}) |")
    lines.extend([
        "", "QPS 计入成功和冲突。延迟从发起 HTTP 到读完响应，分位数用最近秩。"
        "既有预约和审批契约用 HTTP 400 表达冲突，表中保留实际状态码。", "",
        "| 并发 | 各接口 HTTP 状态计数及 P95 |", "| ---: | --- |",
    ])
    for tier in tiers:
        details = []
        for kind in ("预约", "课件", "进度", "审批", "工单"):
            replies = [r for r in tier.replies if r.call.kind == kind]
            statuses = Counter(r.status for r in replies)
            details.append(kind + " " + "/".join(f"{code}×{n}" for code, n in sorted(statuses.items()))
                           + f" ({percentile(replies, 0.95):.0f} ms)")
        lines.append(f"| {tier.concurrency} | {' · '.join(details)} |")
    lines.extend([
        "", "## 客户端分段（ms）", "",
        "以 HTTP/1.1 首次开始发送请求头为界。发送前包含构造请求、等待连接和建连。"
        "发送后包含传输、服务端处理和读取响应。仅统计完整计时，分位数不可相加。", "",
        "| 并发 | 完整样本 | 发送前 P95 | 发送后 P95 |",
        "| ---: | ---: | ---: | ---: |",
    ])
    for tier in tiers:
        traced = [r for r in tier.replies if r.before_send_ms is not None and r.response_ms is not None]
        times = [f"{percentile(traced, 0.95, key):.1f}" if traced else "—"
                 for key in ("before_send_ms", "response_ms")]
        lines.append(f"| {tier.concurrency} | {len(traced)} | {times[0]} | {times[1]} |")
    lines.extend([
        "", "## 按接口与结果拆分延迟", "",
        "单位为 ms。端到端包含组内所有请求。服务端仅统计同时取得两项计时的样本。"
        "排队从提交线程池到工作线程开始，dispatch 包含业务处理和数据库等待。"
        "各列独立取分位数，不能相加或相减。HTTP 200 的业务正确性另由 SQL 和响应审计判断。", "",
        "| 并发 | 接口 | 结果 | 请求数 | 端到端 P50 | 端到端 P95 | 服务端样本 | 排队 P95 | dispatch P95 |",
        "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for tier in tiers:
        lines.extend(latency_breakdown(tier))
    lines.extend([
        "", "## 一致性审计",
        "", "| 并发 | 抢槽胜出 | 同设备重叠对 | 脏写差异 | PG 死锁增量 | 审批一致 | SQL 结论 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ])
    for tier in tiers:
        a = tier.audit
        lines.append(f"| {tier.concurrency} | {a['winners']}/8 | {a['overlap']} | {a['dirty']} "
                     f"| {a['deadlocks']} | {a['matched']}/{SEEDS} "
                     f"| {'通过' if a['sql_passed'] else '失败'} |")
    lines.extend([
        "", "SQL 自连接检查同设备同日半开区间。另按操作键和记录 ID 对账预约、审批与审计，"
        "核对拒绝请求零新增、成功字段一致、审批审计唯一。关闭池连接后核对数据库死锁计数差值。",
        "- PG 活跃会话、连接池借出和锁等待采样峰值（50 ms）" + " · ".join(
            f"{tier.concurrency} 并发 {tier.peaks}" for tier in tiers),
        "- 审批实际落库" + " · ".join(
            f"{t.concurrency} 并发批准 {t.audit['decisions']['approved']}、驳回 {t.audit['decisions']['rejected']}"
            for t in tiers),
    ])
    for tier in tiers:
        if tier.audit["unexpected"]:
            error = tier.audit["unexpected"][0]
            lines.append(f"- {tier.concurrency} 并发异常 {len(tier.audit['unexpected'])} 笔。"
                         f"首例 {error.call.path} HTTP {error.status} {error.data}。")
    example = tiers[-1].audit["example"]
    if example:
        call = example.call.body
        lines.extend([
            "", "## 真实冲突样本", "",
            f"{call['operation_id']} 请求 {call['resource_id']} "
            f"{call['date']} {call['start']}–{call['end']}，返回 HTTP {example.status} / "
            f"{example.reason}，响应指向已占用记录 {example.data['detail']['conflict_with']}。",
        ])
    fence = chr(96) * 3
    lines.extend([
        "", "## 复跑", "",
        "在集成仓库根目录运行。外层 venv 需安装 fastapi==0.115.14、uvicorn==0.34.3 和项目依赖。"
        "有现成 PostgreSQL 16.9 时，也可设置 A5_PG_DSN 指向本机专用库 a5_bench 后直接运行脚本。"
        "压测账号需要该库的 CREATE 权限。每次运行创建并清理自己的 schema。", "",
        fence + "powershell",
        r"python scripts\bench_pg_concurrency.py --pg-bin D:\pg\pg16\pgsql\bin "
        f"--client-mode {client_mode} --report var/bench-{client_mode}.md",
        fence, "", "## 面试追问", "",
        "- **为什么时间键唯一索引还不够？** src/business/resource_tree.py 的 create_resource_booking "
        "在资源锁内检查半开区间，开始时间不同的两笔仍可能重叠。",
        "- **为什么同时批准和驳回也只有一条决定？** src/business/booking.py 的 approve_booking "
        "用带 pending 条件的 UPDATE 抢决定权，再在同一事务写状态和审计。",
        "- **怎么识别 HTTP 假成功？** scripts/bench_pg_concurrency.py 的 audit "
        "用独立 psycopg 连接核对回执、预约字段、审计多重集和拒绝方看到的状态。", "",
    ])
    return "\n".join(lines)


def run(dsn, work, output, client_mode):
    with isolated_schemas(dsn) as (urls, version, run_id):
        tiers = asyncio.run(benchmark(urls, work, client_mode))
    output.write_text(report(tiers, version, run_id, client_mode), encoding="utf-8")
    print(f"Report written to {output}")
    return 0 if all(t.audit["passed"] and len(t.replies) == 1000 for t in tiers) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--pg-dsn", help="local PostgreSQL 16.9 URL for a5_bench")
    source.add_argument("--pg-bin", type=Path, help="native PostgreSQL 16.9 bin directory")
    parser.add_argument("--client-mode", choices=("inline", "process"), default="inline",
                        help="Run the HTTP load generator in this process or a spawned child.")
    parser.add_argument("--report", type=Path, default=ROOT / "reports/T5-PG-CONCURRENCY-BENCH.md")
    args = parser.parse_args()
    dsn = args.pg_dsn or os.getenv("A5_PG_DSN")
    if not args.pg_bin and not dsn:
        parser.error("Set A5_PG_DSN, pass --pg-dsn for a5_bench, or pass --pg-bin for a temporary 16.9 cluster.")
    try:
        scratch = ROOT / "var"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="a5-pg-", dir=scratch) as folder:
            work = Path(folder)
            if args.pg_bin:
                with local_pg(args.pg_bin.resolve(), work) as local_dsn:
                    return run(local_dsn, work, args.report, args.client_mode)
            return run(dsn, work, args.report, args.client_mode)
    except psycopg.Error as error:
        parser.exit(2, f"PostgreSQL setup or audit failed ({type(error).__name__}, SQLSTATE "
                       f"{error.sqlstate or 'unavailable'}). Check the local DSN and CREATE privilege.\n")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
