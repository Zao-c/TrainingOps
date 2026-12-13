"""T3 contracts, immutable storage, projection replay and authenticated HTTP."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from src.api.app import DEMO_SESSIONS, V2Application
from src.business.models import AnomalyReportRow, AnomalyVerificationRow, BookingRow
from src.memory.autodream import AutoDreamConsolidator
from src.memory.injector import MemoryContextInjector, count_tokens
from src.memory.ledger import LedgerIntegrityError, MemoryLedger
from src.memory.schemas import MemoryEvent, MemoryScope
from src.persistence import make_engine
from src.persistence.models import TrainingProgressEventRow, TrainingRunRow
from src.persistence.seed import SYN


START = datetime(2026, 11, 1, tzinfo=timezone.utc)
SCOPE = MemoryScope(tenant_id=SYN["tenant"], user_id=SYN["student_a"], class_id=SYN["class_1"])


@pytest.fixture
def ledger(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'memory.db').as_posix()}")
    try:
        yield MemoryLedger(engine)
    finally:
        engine.dispose()


def event(event_id, day=0, *, scope=SCOPE, topic="工具坐标系标定", kind="struggle",
          source="student_reported", evidence_ref=None, severity=1):
    return MemoryEvent(
        **scope.model_dump(), event_id=event_id, session_id=f"session-{day}",
        topic=topic, kind=kind, summary=f"原文  {event_id}\n第二行 ", occurred_at=START + timedelta(days=day),
        source_type=source, severity=severity, evidence_ref=evidence_ref,
    )


def test_ledger_retries_and_database_reject_update_delete_replace(ledger):
    original = event("original")
    assert ledger.append(original)
    assert not ledger.append(original)
    with pytest.raises(ValueError, match="already exists"):
        ledger.append(event("original", 1))
    fp = ledger.fingerprint(SCOPE)
    for sql in (
        "UPDATE memory_events SET payload = 'other'",
        "DELETE FROM memory_events",
        "INSERT OR REPLACE INTO memory_events SELECT tenant_id, user_id, class_id, event_id, 'other', sha256 "
        "FROM memory_events",
        "INSERT OR REPLACE INTO memory_events(rowid, tenant_id, user_id, class_id, event_id, payload, sha256) "
        "SELECT 1, 'other-tenant', user_id, class_id, event_id, 'other', sha256 FROM memory_events",
    ):
        with pytest.raises(DBAPIError), ledger.engine.begin() as connection:
            connection.exec_driver_sql(sql)
    assert ledger.events(SCOPE) == [original]
    assert ledger.verify(SCOPE, expected=fp)
    assert not ledger.verify(SCOPE, expected="0" * 64)


def test_schema_rejects_extra_fields_and_incoherent_time_windows():
    raw = event("valid").model_dump()
    with pytest.raises(ValidationError, match="extra_forbidden"):
        MemoryEvent.model_validate({**raw, "untrusted_flag": True})
    with pytest.raises(ValidationError, match="timezone_aware"):
        MemoryEvent.model_validate({**raw, "occurred_at": START.replace(tzinfo=None)})


def test_corruption_detected_before_profile_write(ledger):
    ledger.append(event("original"))
    dream = AutoDreamConsolidator(ledger)
    original = dream.consolidate(SCOPE).profile
    fp = ledger.fingerprint(SCOPE)
    # Simulate a privileged operator bypassing the database guard.
    with ledger.engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER memory_events_no_update")
        connection.exec_driver_sql("UPDATE memory_events SET payload = '{}'")
    assert not ledger.verify(SCOPE, expected=fp)
    with pytest.raises(LedgerIntegrityError):
        dream.consolidate(SCOPE)
    assert ledger.profile(SCOPE) == original


def test_verification_requires_provenance_and_later_timestamp(ledger):
    original = event("first")
    other_student = MemoryScope(tenant_id=SCOPE.tenant_id, user_id="student-b", class_id=SCOPE.class_id)
    for row in (
        original,
        event("self-claim", 8, kind="mastery_verified", evidence_ref="student-supplied"),
        event("without-evidence", 9, kind="mastery_verified", source="teacher_verified"),
        event("same-time", kind="mastery_verified", source="teacher_verified", evidence_ref="same-time-review"),
        event("other-verified", 10, scope=other_student, kind="mastery_verified",
              source="teacher_verified", evidence_ref="other-review"),
    ):
        ledger.append(row)
    dream = AutoDreamConsolidator(ledger)
    initial = dream.consolidate(SCOPE)
    assert initial.profile.active_items[0].evidence_event_ids == (original.event_id,)
    assert initial.profile.resolved_count == 0
    pass_event = event("teacher-confirmed", 22, kind="mastery_verified",
                       source="teacher_verified", evidence_ref="review-42")
    ledger.append(pass_event)
    pinned = ledger.fingerprint(SCOPE)
    closed = dream.consolidate(SCOPE)
    assert (closed.before_count, closed.after_count, closed.pruned_resolved_count) == (1, 0, 1)
    assert closed.fingerprint_before == closed.fingerprint_after == pinned
    resolved, = closed.profile.resolved_items
    assert resolved.status == "resolved"
    assert resolved.source_type == "teacher_verified"
    assert (resolved.valid_from, resolved.resolved_at) == (original.occurred_at, pass_event.occurred_at)
    assert resolved.evidence_event_ids == (original.event_id, pass_event.event_id)
    assert ledger.events(SCOPE)[-1].evidence_ref == "review-42"

    recurring = event("recurring", 24)
    ledger.append(recurring)
    with ThreadPoolExecutor(max_workers=1) as worker:
        reopened = dream.consolidate_background(SCOPE, worker).result(timeout=10).profile
    current, = reopened.active_items
    assert current.status == "active" and current.resolved_at is None
    assert current.valid_from == recurring.occurred_at and current.item_id != resolved.item_id
    assert reopened.resolved_items == (resolved,)
    assert not dream.consolidate(SCOPE).changed


def test_habit_merging_and_budget_preserve_priority(ledger):
    for row in (
        event("habit-2", 2, topic="  忘记安全区点检  ", kind="habit_error", severity=4),
        event("less-severe", 1, topic="奇异点前未降速", kind="habit_error", severity=2),
        event("habit-1", 1, topic="忘记安全区点检", kind="habit_error"),
    ):
        ledger.append(row)
    profile = AutoDreamConsolidator(ledger).consolidate(SCOPE).profile
    habit = next(item for item in profile.active_items if item.topic == "忘记安全区点检")
    assert (habit.occurrence_count, habit.severity, habit.evidence_event_ids) == (2, 4, ("habit-1", "habit-2"))
    injector = MemoryContextInjector()
    first = injector.inject(profile.model_copy(update={"active_items": (habit,)}), max_tokens=150)
    limited = injector.inject(profile, max_tokens=first.budget_used)
    assert limited.included_item_ids == (habit.item_id,)
    assert limited.budget_used == count_tokens(limited.text) == first.budget_used
    assert limited.skipped_due_to_budget == 1
    assert injector.inject(profile, max_tokens=0).text == ""


def test_concurrent_retries_do_not_rewrite_snapshot(ledger):
    dream = AutoDreamConsolidator(ledger)
    with ThreadPoolExecutor(max_workers=4) as executor:
        inserted = list(executor.map(ledger.append, [event("same-event")] * 8))
        results = list(executor.map(dream.consolidate, [SCOPE] * 8))
    assert sum(inserted) == 1
    assert sum(result.changed for result in results) == 1
    assert {result.profile.version for result in results} == {1}
    assert all(result.ledger_unchanged for result in results)


def request(app, method, path, payload=None, token="demo-student-a"):
    headers = {"X-Session-Token": token} if token else {}
    body = json.dumps(payload).encode() if payload is not None else b""
    status, response_headers, raw = app.dispatch(method, path, headers, body)
    return status, response_headers, json.loads(raw)


def test_optional_http_and_scope_partition(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_AUTH_MODE", "demo")
    monkeypatch.setenv("V2_MEMORY_ENABLED", "1")
    paths = [str(tmp_path / name) for name in ("core.db", "ckpt.db", "trace.jsonl")]
    profile_path = "/api/memory/profile"
    consolidate_path = "/api/memory/consolidate"
    assert request(V2Application(*paths, use_rag=False, enable_memory=False), "GET", profile_path)[0] == 404
    app = V2Application(*paths, use_rag=False)
    monkeypatch.setitem(DEMO_SESSIONS, "t3-same-class-student", {
        "user_id": "student-b-private", "role": "student", "class_scope_ids": [SCOPE.class_id],
    })
    distractors = (
        MemoryScope(tenant_id=SCOPE.tenant_id, user_id="student-b-private", class_id=SCOPE.class_id),
        MemoryScope(tenant_id=SCOPE.tenant_id, user_id=SCOPE.user_id, class_id=SYN["class_2"]),
        MemoryScope(tenant_id="tenant-b", user_id=SCOPE.user_id, class_id=SCOPE.class_id),
    )
    app.memory.ledger.append(event("same-id", topic="本人的卡点"))
    for index, scope in enumerate(distractors):
        app.memory.ledger.append(event("same-id", scope=scope, topic=f"private-{index}"))
        app.memory.consolidator.consolidate(scope)
    status, _, denied = request(app, "GET", profile_path, token=None)
    assert (status, denied["fail_code"]) == (403, "FAIL_AUTHZ")
    for method, path, body, token in (
        ("GET", profile_path + "?user_id=student-b-private", None, "demo-student-a"),
        ("GET", profile_path + "?tenant_id=tenant-b", None, "demo-student-a"),
        ("GET", profile_path + "?class_id=" + SYN["class_2"], None, "demo-student-a"),
        ("POST", consolidate_path, {"user_id": "student-b-private"}, "demo-student-a"),
        ("POST", consolidate_path, {"class_id": SYN["class_2"]}, "demo-student-a"),
        ("POST", consolidate_path + "?class_id=" + SCOPE.class_id + "&class_id=" + SYN["class_2"],
         None, "demo-student-a"),
        ("GET", profile_path, None, "demo-teacher-1"),
    ):
        status, _, result = request(app, method, path, body, token=token)
        assert (status, result["fail_code"]) == (403, "FAIL_AUTHZ")
    status, _, first = request(app, "POST", consolidate_path)
    assert status == 200 and first["ledger_unchanged"] and first["changed"]
    assert not request(app, "POST", consolidate_path)[2]["changed"]
    status, headers, result = request(app, "GET", profile_path + "?class_id=CLASS-SYN-BUS-1")
    assert status == 200 and headers["Cache-Control"] == "private, no-store"
    profile = result["profile"]
    assert profile["version"] == 1 and "resolved_items" not in profile
    assert [item["topic"] for item in profile["active_items"]] == ["本人的卡点"]
    peer = request(app, "GET", profile_path, token="t3-same-class-student")[2]["profile"]
    assert [item["topic"] for item in peer["active_items"]] == ["private-0"]
    assert request(app, "GET", "/api/health")[0] == 200


def test_hard_facts_use_scoped_run_and_are_read_live(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_AUTH_MODE", "demo")
    paths = [str(tmp_path / name) for name in ("core.db", "ckpt.db", "trace.jsonl")]
    app = V2Application(*paths, use_rag=False, enable_memory=True)
    with app.Session.begin() as session:
        session.add(TrainingProgressEventRow(
            event_id="progress", operation_id="progress-op", training_run_id=SYN["run_a"],
            user_id=SCOPE.user_id, task_version_id=SYN["task_version"], step_no=1,
            event="step_done", created_at=START.isoformat(),
        ))
        session.add(TrainingRunRow(
            training_run_id="foreign-run", user_id=SCOPE.user_id, tenant_id="other-tenant",
            class_id=SCOPE.class_id, published_task_id=SYN["published_task"],
            task_version_id=SYN["task_version"],
        ))
    baseline = app.memory.hard_facts(SCOPE)
    with app.extended.Session.begin() as session:
        for key, run in (("mine", SYN["run_a"]), ("foreign", "foreign-run"), ("unscoped", "")):
            session.add(BookingRow(
                booking_id=key, class_id="CLASS-SYN-BUS-1", student_user_id=SCOPE.user_id,
                equipment_id=key, time_slot="t3-slot", status="approved", operation_id=f"book-{key}",
                training_run_id=run, created_at=START.isoformat(),
            ))
            session.add(AnomalyReportRow(
                report_id=key, reporter_run_id=run, class_id="CLASS-SYN-BUS-1", reporter_user_id=SCOPE.user_id,
                operation_id=f"report-{key}", category="DEVICE", severity=1, description="test",
                created_at=START.isoformat(),
            ))
    profile_path = "/api/memory/profile"
    post = request(app, "POST", "/api/memory/consolidate")[2]["profile"]["hard_facts_ref"]
    assert post["current_progress"]["training_run_id"] == SYN["run_a"]
    assert post["current_progress"]["completed_steps"] == 1
    assert post["active_booking_count"] == baseline["active_booking_count"] + 1
    assert post["pending_verification_count"] == baseline["pending_verification_count"] + 1
    with app.extended.Session.begin() as session:
        session.add(AnomalyVerificationRow(
            verification_id="review", report_id="mine", class_id=SCOPE.class_id,
            teacher_user_id=SYN["teacher"], operation_id="verify-mine", verdict="teacher_verified",
            created_at=START.isoformat(),
        ))
    live = request(app, "GET", profile_path)[2]["profile"]["hard_facts_ref"]
    assert live["pending_verification_count"] == baseline["pending_verification_count"]
    assert live["current_progress"] == post["current_progress"]
