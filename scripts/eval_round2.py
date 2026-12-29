"""Synthetic Round 2 scenarios through the production dispatch and persisted state."""

import argparse
import json
from time import perf_counter
from src.agent.troubleshoot_flow import SyntheticManualIndex
from src.api.troubleshoot_routes import TroubleshootHandlers
from src.contracts import ContractError, TrustedContext
from src.persistence.db import Base, make_engine, make_session_factory

SCENES = {
    "dev": (
        "P-2101",
        "P-2101-R",
        [
            ("历史报警 {a}", None),
            ("之前报{a}，当前报警 {b}", 32),
            ("记录 {a}，已清除", None),
            ("当前报警 {a}，历史记录 {b}", 31),
            ("不是 {a}", None),
            ("可能是{a}？", None),
            ("报警 {a} 或 {b}", None),
            ("控制台报{b}", 32),
            ("当前：{a}", 31),
            ("ALARM HISTORY: {a}", None),
            ("No active alarm. History: {b}", None),
            ("当前报警 X-3030，历史{a}", None),
        ],
    ),
    "reserve": (
        "V-4022",
        "XM-7755",
        [
            ("过往记录 {b}", None),
            ("上次 {a}；现在显示 {b}", 32),
            ("昨天 {b}，今天没有报警", None),
            ("当前故障码 {b}；之前出现{a}", 32),
            ("并非{a}", None),
            ("疑似 {b}", None),
            ("显示 {a}/{b}", None),
            ("分拣站报警【{b}】", 32),
            ("传感器报{a}。", 31),
            ("FAULT HISTORY: {b}", None),
            ("History {b}; Active alarm: {a}", 31),
            ("无法确认{a}", None),
        ],
    ),
}


def run(split):
    a, b, phrases = SCENES[split]
    engine = make_engine()
    Base.metadata.create_all(engine)
    entries = [
        dict(alarm_code=code, page=page, title="sim", steps=["sim"] * 3)
        for code, page in [(a, 31), (b, 32)]
    ]
    api = TroubleshootHandlers(
        make_session_factory(engine),
        max_attempts=2,
        retriever=SyntheticManualIndex(entries),
    )

    def identity(name="owner", role="student", tenant="test", classes=("lab",)):
        return TrustedContext.from_session(
            name, role, tenant, classes, "trace", "request"
        )

    owner = identity()

    def post(route, actor=owner, **data):
        return api.dispatch(
            "POST", "/api/troubleshoot/" + route, {}, actor, {"class_id": "lab", **data}
        )[1]

    def state(sid, actor=owner):
        return api.dispatch(
            "GET", "/api/troubleshoot/state", {"session_id": sid}, actor, {}
        )[1]

    def start(name, **kw):
        return post("start", symptom=name, alarm_code=a, **kw)["session_id"]

    def step(sid, i, outcome, key, actor=owner):
        return post(
            "step",
            actor,
            session_id=sid,
            step_index=i,
            outcome=outcome,
            operation_id=key,
        )

    outcomes = []

    def record(group, name, actual, expected):
        outcomes.append(
            dict(
                group=group,
                case=name,
                actual=actual,
                expected=expected,
                ok=actual == expected,
            )
        )

    begin = perf_counter()
    for prompt, page in phrases:
        phrase = prompt.format(a=a, b=b)
        result = post("start", symptom=phrase)
        record(
            "answer" if page else "abstain",
            phrase,
            [hit["page"] for hit in result["citations"]],
            [page] if page else [],
        )
    sid = start("access")
    for label, actor in [
        ("peer", identity("other")),
        ("teacher", identity("instructor", "teacher")),
        ("outside", identity(tenant="other")),
        ("revoked", identity(classes=("elsewhere",))),
    ]:
        for op in ("read", "write"):
            try:
                if op == "read":
                    state(sid, actor)
                else:
                    step(sid, 1, "resolved", label, actor)
                denied = False
            except ContractError as e:
                denied = e.fail_code.name in ("FAIL_AUTHZ", "FAIL_NOT_FOUND")
            record("access", label + "_" + op, denied, True)
    record("access", "unchanged", len(state(sid)["steps"]), 0)
    record(
        "session",
        "task separation",
        start("same", task_version_id="v1") != start("same", task_version_id="v2"),
        True,
    )
    record("session", "start retry", start("retry") == start("retry"), True)
    fail, done, danger = "still_failing", "resolved", "safety_hazard"
    opened, closed, teacher = "VERIFY_STEP", "RESOLVED", "ESCALATE_TO_TEACHER"
    late = 2 if split == "dev" else 5
    cases = [
        ("late only", [(late, done, "late")], opened, 0, None),
        ("out of order", [(1, fail, "a"), (late + 1, fail, "b")], opened, 1, None),
        ("duplicate operation", [(1, fail, "a"), (2, done, "a")], opened, 1, None),
        ("duplicate index", [(1, fail, "a"), (1, fail, "b")], opened, 1, None),
        ("hazard first", [(late, danger, "a")], teacher, 1, "safety_hazard"),
        (
            "hazard on retry",
            [(1, fail, "a"), (1, danger, "a")],
            teacher,
            1,
            "safety_hazard",
        ),
        (
            "hazard after escalation",
            [(1, fail, "a"), (2, fail, "b"), (3, danger, "c")],
            teacher,
            2,
            "safety_hazard",
        ),
        ("normal", [(1, fail, "a"), (2, done, "b")], closed, 2, None),
        (
            "recovery",
            [(late, fail, "b"), (1, fail, "a"), (2, done, "b")],
            closed,
            2,
            None,
        ),
    ]
    for label, events, expected, count, trigger in cases:
        sid = start(label)
        for i, action, key in events:
            try:
                step(sid, i, action, key)
            except ContractError as exc:
                if exc.fail_code.name != "FAIL_SCHEMA" or i <= 1 or action == danger:
                    raise
        view = state(sid)
        proposal = view["proposal"] or {}
        record(
            "flow",
            label,
            [view["state"], len(view["steps"]), proposal.get("reason")],
            [expected, count, trigger],
        )
    engine.dispose()
    return dict(
        split=split,
        n=len(outcomes),
        passed=sum(x["ok"] for x in outcomes),
        ms=round(1000 * (perf_counter() - begin), 2),
        cases=outcomes,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=SCENES, required=True)
    print(json.dumps(run(parser.parse_args().split), ensure_ascii=False))
