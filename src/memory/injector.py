"""Generate a bounded context from active learning-memory items."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

from .schemas import StudentMemoryProfile


def count_tokens(text: str) -> int:
    """Count UTF-8 byte tokens, a conservative byte-level BPE text budget."""
    return len(text.encode("utf-8"))


@dataclass(frozen=True)
class MemoryInjection:
    text: str
    budget_used: int
    pruned_resolved_count: int
    included_item_ids: tuple[str, ...]
    skipped_due_to_budget: int


class MemoryContextInjector:
    def __init__(self, token_counter: Callable[[str], int] = count_tokens):
        self.token_counter = token_counter

    def inject(self, profile: StudentMemoryProfile, *, max_tokens: int) -> MemoryInjection:
        if type(max_tokens) is not int or max_tokens < 0:
            raise ValueError("max_tokens must be a non-negative integer")
        active = sorted(
            (item for item in profile.active_items if item.status == "active"),
            key=lambda item: (-item.severity, -item.occurrence_count, item.topic, item.item_id),
        )
        lines = []
        included = []
        used = 0
        for item in active:
            category = "习惯错误" if item.category == "habit_error" else "学习卡点"
            topic = json.dumps(item.topic, ensure_ascii=False)
            line = f"- {category} {topic}（{item.occurrence_count}次）"
            candidate = "\n".join([*lines, line])
            cost = self.token_counter(candidate)
            if cost > max_tokens:
                break
            lines.append(line)
            included.append(item.item_id)
            used = cost
        return MemoryInjection(
            text="\n".join(lines), budget_used=used,
            pruned_resolved_count=profile.resolved_count, included_item_ids=tuple(included),
            skipped_due_to_budget=len(active) - len(included),
        )
