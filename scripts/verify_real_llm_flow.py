"""Run the chapter assistant and confirmed-write acceptance against fresh demo DBs."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.run_demo import demo_router_factory
from scripts.seed_learning_demo import seed_learning_demo
from src.agent.model_router import DEFAULT_MODEL, load_cred
from src.api.app import V2Application, make_server
from src.auth.seed import SEED_PASSWORD

QUESTION = "请解释上机前安全检查"
DIFFICULTY = "第二步还不会，帮我记录一下"
COUNTS = {
    "core.db": ("difficulty_records", "audit_records"),
    "core.db-bus.db": ("anomaly_reports", "bookings", "audit_bookings"),
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def configure_local_demo():
    if os.getenv("V2_ENV", "").strip().lower() in ("production", "prod"):
        raise RuntimeError("verification requires a development environment")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                 "V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN"):
        os.environ.pop(name, None)
        os.environ.pop(name.lower(), None)
    os.environ.update(NO_PROXY="*", V2_ENV="development", V2_AUTH_MODE="real",
                      V2_ALLOW_TEST_IDENTITY_SEED="1")


@contextmanager
def classroom(workdir, factory, port=0):
    workdir.mkdir()
    app = V2Application(str(workdir / "core.db"), str(workdir / "checkpoints.db"),
                        str(workdir / "trace.jsonl"), rag_source="none",
                        router_factory=factory)
    try:
        seed_learning_demo(app.Session)
        with make_server(app, "127.0.0.1", port) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield "http://127.0.0.1:%d" % server.server_address[1]
            finally:
                server.shutdown()
                worker.join()
    finally:
        app.engine.dispose()
        app.extended.bus_engine.dispose()


def request(client, method, path, payload=None):
    started = perf_counter()
    with client.stream(method, path, json=payload) as response:
        first_response = perf_counter()
        response.raise_for_status()
        body = response.read()
    return json.loads(body), {
        "response_headers_ms": round((first_response - started) * 1000, 1),
        "total_ms": round((perf_counter() - started) * 1000, 1),
    }


def login_and_find_lessons(client):
    auth, _ = request(client, "POST", "/api/auth/login",
                      {"username": "student_a", "password": SEED_PASSWORD})
    client.headers["X-Session-Token"] = auth["token"]
    courses, _ = request(client, "GET", "/api/student/courses")
    course = next(item for item in courses["courses"] if item["course_code"] == "ROB-201")
    detail, _ = request(client, "GET", "/api/student/courses/" + course["project_id"])
    return detail["course"]["lessons"][:2]


def turn(client, lesson, thread, **body):
    return request(client, "POST", "/api/agent/turn",
                   dict(body, thread_id=thread, lesson_id=lesson["lesson_id"]))


def business_counts(workdir):
    counts = {}
    for file_name, tables in COUNTS.items():
        conn = sqlite3.connect((workdir / file_name).as_uri() + "?mode=ro", uri=True)
        try:
            for table in tables:
                counts[table] = conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        finally:
            conn.close()
    return counts


def verify_answer(client, lesson, real):
    answer, timing = turn(client, lesson, uuid4().hex, mode="start", message=QUESTION)
    require(answer["retrieval_status"] == "HIT", "chapter lookup did not hit")
    require(answer["model_status"] == ("REAL_MODEL" if real else "LOCAL_SUBSTITUTE"),
            "unexpected answer status: %s" % answer["model_status"])
    require(answer["answer_mode"] == ("courseware_model_extract" if real else "courseware_extract"),
            "unexpected answer mode")
    require("确认安全区内无人、无障碍物" in answer["answer"], "answer missed the safety criterion")
    citations = answer["rag_citations"]
    require(len(citations) == 1 and citations[0]["locator"] == "第 2 页", "wrong citation")
    citation, _ = request(client, "GET", "/api/student/lessons/%s/learning/citations/%s" %
                          (lesson["lesson_id"], citations[0]["chunk_id"]))
    require(citation["citation"]["lesson_id"] == lesson["lesson_id"] and
            all(line in citation["citation"]["context_text"] for line in answer["answer"].splitlines()),
            "answer and citation did not independently read back")
    route = answer["route_meta"] or {}
    calls = answer["answer_model_calls"]
    if real:
        require(route["http_status"] == 200 and len(calls) == 1 and calls[0]["http_status"] == 200,
                "both live model calls must return HTTP 200")
        require(route.get("usage", {}).get("total_tokens", 0) > 0
                and calls[0]["usage"].get("total_tokens", 0) > 0, "live token usage missing")
    return dict(timing, question=QUESTION, answer=answer["answer"], cited_page=citations[0]["locator"],
                acceptance_checks="3/3", router_usage=route.get("usage"),
                router_ms=route.get("latency_ms"), model_calls=calls)


def verify_write(client, workdir, lesson):
    thread = uuid4().hex
    before = business_counts(workdir)
    proposed, timing = turn(client, lesson, thread, mode="start", message=DIFFICULTY)
    route = proposed["route_meta"] or {}
    require(route.get("http_status") == 200 and not route.get("degraded")
            and route.get("model_tool_call") == "REQUEST_DIFFICULTY", "model did not route the proposal")
    require((proposed["interrupt_value"] or {}).get("kind") == "HUMAN_CONFIRM_REQUIRED",
            "missing human confirmation")
    require(business_counts(workdir) == before, "proposal wrote business data")
    committed, confirm_time = turn(client, lesson, thread, mode="resume", confirm_action="CONFIRM")
    op = proposed["operation_id"]
    require(committed["readback_found"] is True and committed["created"] is True
            and committed["operation_id"] == op, "commit/readback failed")
    expected = dict(before, difficulty_records=before["difficulty_records"] + 1,
                    audit_records=before["audit_records"] + 1)
    require(business_counts(workdir) == expected, "unexpected rows after confirmation")
    conn = sqlite3.connect((workdir / "core.db").as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT d.record_id, d.summary, d.status, c.task_version_id, a.record_id "
            "FROM difficulty_records d JOIN audit_records a ON a.operation_id=d.operation_id "
            "JOIN task_claims c ON c.training_run_id=d.training_run_id WHERE d.operation_id=?",
            (op,),
        ).fetchall()
    finally:
        conn.close()
    require(len(rows) == 1, "expected a single record and matching audit")
    record_id, summary, status, version, audit_record_id = rows[0]
    require(summary == DIFFICULTY and record_id == audit_record_id
            and status == "student_reported" and version == lesson["task"]["version_id"],
            "independent SQL readback disagreed")
    return {"proposal": timing, "confirm": confirm_time, "router_usage": route.get("usage"),
            "operation_id": op, "record_id": record_id, "task_version_id": version, "summary": summary,
            "before_and_proposed": before, "after_confirm": expected}


def verify_degraded(client, workdir, lesson):
    before = business_counts(workdir)
    turn_data, timing = turn(client, lesson, uuid4().hex, mode="start", message=DIFFICULTY)
    status = (turn_data["route_meta"] or {}).get("http_status")
    require(status == 401 and turn_data["model_status"] == "DEGRADED"
            and turn_data["failure_kind"] == "ROUTER_DEGRADED"
            and not turn_data["interrupt_value"] and not turn_data["operation_id"],
            "expected rejected provider credentials and a read-only downgrade (%s)" % status)
    require(business_counts(workdir) == before, "degraded turn wrote business data")
    return dict(timing, input=DIFFICULTY, model_status="DEGRADED", http_status=status,
                answer=turn_data["answer"], counts_before_and_after=before)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", type=Path, required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--serve", type=int, metavar="PORT",
                        help="serve the seeded real-model demo on loopback instead of verifying")
    args = parser.parse_args()
    configure_local_demo()
    _, provider_url = load_cred(str(args.credential_file))
    real = demo_router_factory(str(args.credential_file), model=args.model, course_answers=True)
    with TemporaryDirectory(prefix="trainingops-t0-") as tmp:
        root = Path(tmp).resolve()
        if args.serve is not None:
            with classroom(root / "real", real, args.serve) as url:
                print(url + "/app/learn", flush=True)
                stop = Event()
                try:
                    while not stop.wait(1):
                        pass
                except KeyboardInterrupt:
                    pass
            return
        results = {"model": args.model}
        for label, factory in (("local", None), ("real", real)):
            workdir = root / label
            with classroom(workdir, factory) as url, httpx.Client(
                    base_url=url, trust_env=False, timeout=150) as client:
                first, second = login_and_find_lessons(client)
                results[label] = verify_answer(client, first, real=bool(factory))
                if factory:
                    results["write"] = verify_write(client, workdir, second)
        invalid = root / "invalid.json"
        invalid.write_text(json.dumps({"providers": {"deepseek": {
            "api_key": "invalid-trainingops-t0-probe", "base_url": provider_url,
        }}}), encoding="utf-8")
        fault = demo_router_factory(str(invalid), model=args.model, course_answers=True)
        workdir = root / "fault"
        with classroom(workdir, fault) as url, httpx.Client(
                base_url=url, trust_env=False, timeout=150) as client:
            _, second = login_and_find_lessons(client)
            results["fault"] = verify_degraded(client, workdir, second)
        print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
