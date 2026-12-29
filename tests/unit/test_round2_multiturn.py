"""Synthetic conversational regression tests, isolated in-memory database."""

import pytest
from scripts.eval_round2 import run
from src.agent.troubleshoot_flow import SyntheticManualIndex


@pytest.mark.parametrize("split", ["dev", "reserve"])
def test_round2_multiturn_dispatch(split):
    report = run(split)
    assert report["n"] == 32
    assert not [item for item in report["cases"] if not item["ok"]]


@pytest.mark.parametrize(
    "prompt", ["不是 E-1201", "历史 E-3305", "ALARM HISTORY: E-1201"]
)
def test_archived_or_negated_code_never_authorizes_a_manual_answer(prompt):
    assert not SyntheticManualIndex().search(prompt)["found"]


def test_history_does_not_override_current_alarm():
    reply = SyntheticManualIndex().search("历史报警 E-3305，当前 E-1201")
    assert [item["page"] for item in reply["citations"]] == [42]
