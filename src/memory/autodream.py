"""Offline replay of recorded learning observations into valid-time windows."""
from __future__ import annotations

import json
import unicodedata
from concurrent.futures import Executor, Future
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Callable

from pydantic import JsonValue

from .ledger import LedgerIntegrityError, MemoryLedger
from .schemas import Category, ConsolidationResult, MemoryEvent, MemoryScope, ProfileItem, StoredMemoryProfile


@dataclass
class _OpenWindow:
    item: ProfileItem
    last_seen: datetime
    event_ids: list[str]


def _topic_key(topic: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", topic).casefold().split())


def _new_window(event: MemoryEvent, category: Category) -> _OpenWindow:
    key = json.dumps([event.key(), category, event.event_id]).encode("utf-8")
    item = ProfileItem(
        item_id="memory-" + sha256(key).hexdigest(), topic=event.topic,
        category=category, status="active", valid_from=event.occurred_at,
        occurrence_count=1, evidence_event_ids=(event.event_id,),
        source_type=event.source_type, severity=event.severity,
        note="多轮练习中的习惯性错误" if category == "habit_error" else "练习或排障中记录的卡点",
    )
    return _OpenWindow(item, event.occurred_at, [event.event_id])


def _replay(events: list[MemoryEvent]) -> tuple[tuple[ProfileItem, ...], tuple[ProfileItem, ...]]:
    windows: dict[tuple[str, Category], _OpenWindow] = {}
    archive = []
    # Observations at the same instant precede a mastery claim so a timestamp tie
    # cannot overwrite conflicting evidence based on lexicographic event IDs.
    ordered = sorted(events, key=lambda event: (
        event.occurred_at, event.kind == "mastery_verified", event.event_id,
    ))
    for event in ordered:
        topic = _topic_key(event.topic)
        if event.kind == "mastery_verified":
            if event.source_type != "teacher_verified" or event.evidence_ref is None:
                continue
            for category in ("weakness", "habit_error"):
                key = (topic, category)
                window = windows.get(key)
                if window is None or event.occurred_at <= window.last_seen:
                    continue
                archive.append(window.item.model_copy(update={
                    "status": "resolved", "resolved_at": event.occurred_at,
                    "occurrence_count": len(window.event_ids),
                    "evidence_event_ids": (*window.event_ids, event.event_id),
                    "source_type": event.source_type, "note": "已核验掌握",
                }))
                del windows[key]
            continue

        category = "habit_error" if event.kind == "habit_error" else "weakness"
        key = (topic, category)
        window = windows.get(key)
        if window is None:
            windows[key] = _new_window(event, category)
            continue
        window.last_seen = event.occurred_at
        window.event_ids.append(event.event_id)
        if event.severity > window.item.severity:
            window.item = window.item.model_copy(update={"severity": event.severity})

    active = tuple(window.item.model_copy(update={
        "occurrence_count": len(window.event_ids), "evidence_event_ids": tuple(window.event_ids),
    }) for window in windows.values())
    return active, tuple(archive)


class AutoDreamConsolidator:
    def __init__(self, ledger: MemoryLedger,
                 hard_facts_reader: Callable[[MemoryScope], dict[str, JsonValue]] | None = None):
        self.ledger = ledger
        self.hard_facts_reader = hard_facts_reader

    def consolidate(self, scope: MemoryScope) -> ConsolidationResult:
        ledger = self.ledger
        # Read the independent business store before taking the ledger transaction.
        hard_facts = self.hard_facts_reader(scope) if self.hard_facts_reader is not None else {}
        with ledger._transaction(scope) as conn:
            previous = ledger._profile(conn, scope)
            events, before = ledger._snapshot(conn, scope)
            active, archive = _replay(events)
            changed = previous is None or (
                active, archive, hard_facts,
            ) != (previous.active_items, previous.resolved_items, previous.hard_facts_ref)
            profile = previous
            if changed:
                profile = StoredMemoryProfile(
                    tenant_id=scope.tenant_id, user_id=scope.user_id, class_id=scope.class_id,
                    active_items=active, resolved_items=archive, resolved_count=len(archive),
                    hard_facts_ref=hard_facts, last_consolidated_at=datetime.now(timezone.utc),
                    version=previous.version + 1 if previous is not None else 1,
                )
                ledger._save_profile(conn, profile, exists=previous is not None)
            _, after = ledger._snapshot(conn, scope)
            if before != after:
                raise LedgerIntegrityError("scoped memory ledger changed during consolidation")

        return ConsolidationResult(
            profile=profile, before_count=len(previous.active_items) if previous is not None else 0,
            after_count=len(active), pruned_resolved_count=len(archive),
            fingerprint_before=before, fingerprint_after=after, ledger_unchanged=True, changed=changed,
        )

    def consolidate_background(self, scope: MemoryScope, executor: Executor) -> Future[ConsolidationResult]:
        """Submit to a caller-owned background thread pool."""
        return executor.submit(self.consolidate, scope)
