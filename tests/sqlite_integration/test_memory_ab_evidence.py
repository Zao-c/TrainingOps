"""Machine-readable evidence must describe the actual replay and its checks."""
import json

from scripts.run_t3_memory_ab import run
from src.memory.injector import count_tokens


def test_memory_ab_evidence_matches_replayed_fixture(tmp_path):
    target = tmp_path / "evidence" / "memory.json"
    assert run(count_tokens, "UTF-8 byte proxy", target)
    result = json.loads(target.read_text(encoding="utf-8"))
    assert result["fixture"] == "synthetic-nine-session-replay"
    assert result["history_sessions"] == 9
    assert result["probe_session"] == 10
    assert result["external_model_calls"] == 0
    context = result["context"]
    assert context["compact_count"] <= context["budget"]
    assert context["reduction"] == 1 - context["compact_count"] / context["baseline_count"]
    assert result["old_topic_hits"] == {"baseline": 3, "compact": 0, "total": 3}
    assert result["active_topic_hits"] == {"baseline": 2, "compact": 2, "total": 2}
    assert result["isolation_probe_hits"] == {"baseline": 0, "compact": 0, "total": 5}
    assert result["ledger_intact"] and result["passed"]
    assert all(result["checks"].values())
