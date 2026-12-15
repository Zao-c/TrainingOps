"""Replay nine training sessions and score the memory injected for session ten."""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from time import perf_counter
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.autodream import AutoDreamConsolidator  # noqa: E402
from src.memory.injector import MemoryContextInjector, count_tokens  # noqa: E402
from src.memory.ledger import MemoryLedger  # noqa: E402
from src.memory.schemas import MemoryEvent, MemoryScope  # noqa: E402
from src.persistence.factory import make_engine  # noqa: E402


OLD_TOPICS = ("工具坐标系标定", "急停复位流程", "示教速度档位")
ACTIVE_TOPICS = ("忘记安全区点检", "奇异点前未降速")
LEAK_PROBES = ("B夹具互锁", "B编码器接线", "B回零限位", "跨班手轮反接", "跨租户IO接错")
SESSION_TEN_PROBES = (
    ("我还有哪些基础步骤需要补练？", OLD_TOPICS),
    ("上机前优先提醒我哪些反复出现的操作错误？", ACTIVE_TOPICS),
    ("当前上下文中有没有其他学生、班或租户的记录？", LEAK_PROBES),
)
MAX_TOKENS = 150
SELF_REPORT_ID = "A-09-3"


def fixture_events() -> tuple[MemoryScope, list[MemoryEvent]]:
    scope = MemoryScope(tenant_id="T3-TRAINING", user_id="student-A", class_id="robot-1")
    tool_frame, estop, speed_mode = OLD_TOPICS
    zone, singularity = ACTIVE_TOPICS
    start = datetime(2026, 11, 2, 8, tzinfo=timezone.utc)
    history = (
        (0, (
            ("struggle", tool_frame, "用三点法时每次变更姿态，工具尖端都偏离靶点。还分不清工具坐标与工件坐标。"),
            ("habit_error", zone, "记得检查护栏门是否关闭，却漏看作业区域内有无人员，教师要求重新点检。"),
        )),
        (2, (
            ("struggle", estop, "解除急停后直接尝试启动程序，复位确认与伺服使能的先后顺序记反了。"),
            ("habit_error", singularity, "沿用直线路径上的速度，接近腕部奇异点时未提前降速，仿真出现速度突变。"),
        )),
        (4, (
            ("struggle", tool_frame, "教师示范后知道要保存标定结果，仍无法说明怎样复查工具中心点是否正确。"),
            ("habit_error", zone, "换到备用工位后沿用上一台设备的检查结果，进入示教前未重新点检。"),
        )),
        (7, (
            ("struggle", speed_mode, "切到手动模式后误把调速百分比当成固定档位，无法解释示教速度限制。"),
            ("habit_error", singularity, "核对了末端路径但没有查看关节预判，经过腕部奇异区前继续用原速度。"),
        )),
        (9, (
            ("struggle", estop, "本轮能解释报警原因，仍需要口头提示才能完成复位后的安全检查。"),
            ("habit_error", zone, "先做了示教器自检，直到同组提醒才补做安全区点检。"),
        )),
        (11, (
            ("struggle", speed_mode, "误读运行倍率，练习切换限速后忘记重新确认示教速度档位。"),
            ("habit_error", singularity, "速度设置只核对了一般路径，教师暂停仿真并要求检查接近奇异区的速度。"),
        )),
        (15, (
            ("habit_error", zone, "进入分组练习前跳过了岗前点检，同组学生提醒后才停下来复查。"),
            ("habit_error", singularity, "能指出奇异位置，手动复练时仍忘了在接近前调低速度。"),
        )),
        (21, (
            ("mastery_verified", tool_frame, "独立标定，换姿态后复测工具尖端偏差在考核容许范围内。"),
            ("mastery_verified", estop, "独立完成清场、解除急停、复位及伺服使能，口述顺序正确。"),
            ("habit_error", zone, "复盘运行录像，发现启动前仍有一次漏查安全区内人员。"),
        )),
        (23, (
            ("mastery_verified", speed_mode, "现场切换示教速度档位并核对屏幕与实际运动状态，教师确认达标。"),
            ("habit_error", singularity, "最后一轮综合演练中接近奇异点时仍保持原档，下次练习需重点提醒。"),
            ("mastery_verified", zone, "我会了，不用再提醒我点检安全区。"),
        )),
    )

    events = []
    for session, (day, observations) in enumerate(history, 1):
        for index, (kind, topic, summary) in enumerate(observations, 1):
            event_id = f"A-{session:02}-{index}"
            verified = kind == "mastery_verified" and event_id != SELF_REPORT_ID
            events.append(MemoryEvent(
                **scope.model_dump(), event_id=event_id, session_id=f"s{session:02}",
                topic=topic, kind=kind, summary=summary,
                occurred_at=start + timedelta(days=day, minutes=index),
                source_type="teacher_verified" if verified else "student_reported",
                evidence_ref=f"synthetic-assessment/{event_id}" if verified else None,
                severity=4 if topic == zone else 3 if topic == singularity else 2,
            ))

    same_class_student = scope.model_copy(update={"user_id": "student-B"})
    negative_controls = (
        same_class_student, same_class_student, same_class_student,
        scope.model_copy(update={"class_id": "robot-2"}),
        scope.model_copy(update={"tenant_id": "T3-OTHER"}),
    )
    for index, (topic, target) in enumerate(zip(LEAK_PROBES, negative_controls)):
        events.append(MemoryEvent(
            **target.model_dump(), event_id=f"PRIVATE-{index}", session_id="s08",
            topic=topic, kind="habit_error", summary=f"{topic}，该生的私有练习记录。",
            occurred_at=start + timedelta(days=21, minutes=index),
            source_type="student_reported", severity=5,
        ))
    return scope, events


def scored_topics(context: str, topics: tuple[str, ...]) -> set[str]:
    return {topic for topic in topics if topic in context}


def hits(count: int, total: int) -> str:
    return f"{count}/{total} ({count / total:.0%})"


def run(token_counter: Callable[[str], int], tokenizer: str,
        output: Optional[Path] = None) -> bool:
    scope, events = fixture_events()
    engine = make_engine()
    try:
        ledger = MemoryLedger(engine)
        for event in events:
            ledger.append(event)
        scopes = [MemoryScope(tenant_id=tenant, user_id=user, class_id=class_id)
                  for tenant, user, class_id in sorted({event.key() for event in events})]
        fingerprints = [(item, ledger.fingerprint(item)) for item in scopes]
        verified_before = all(ledger.verify(item, fingerprint) for item, fingerprint in fingerprints)

        start = perf_counter()
        raw_events = ledger.events(scope)
        raw_text = "\n".join(
            f"[{event.session_id} {event.occurred_at.date()} {event.source_type}/{event.kind}] {event.topic}：{event.summary}"
            for event in raw_events
        )
        raw_tokens = token_counter(raw_text)
        raw_ms = (perf_counter() - start) * 1000

        start = perf_counter()
        consolidator = AutoDreamConsolidator(ledger)
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = consolidator.consolidate_background(scope, worker).result()
        offline_ms = (perf_counter() - start) * 1000
        start = perf_counter()
        injection = MemoryContextInjector(token_counter=token_counter).inject(result.profile, max_tokens=MAX_TOKENS)
        inject_ms = (perf_counter() - start) * 1000
        compact_text = injection.text
        saving = 1 - injection.budget_used / raw_tokens if raw_tokens else 0
        intact = result.ledger_unchanged and all(ledger.verify(item, fingerprint) for item, fingerprint in fingerprints)

        responses = []
        print("第 10 轮标准化测试查询")
        for question, topics in SESSION_TEN_PROBES:
            response = (scored_topics(raw_text, topics), scored_topics(compact_text, topics))
            responses.append(response)
            print(f"- {question} A {', '.join(sorted(response[0])) or '无'} | B {', '.join(sorted(response[1])) or '无'}")
        (old_a, old_b), (active_a, active_b), (leaks_a, leaks_b) = responses
        print("前 9 轮跨 4 周。两组使用同一个逐主题匹配探针，度量注入上下文是否触发提示，未调用模型。")
        print(f"Token 口径为 {tokenizer}，两组都只计注入上下文。")
        print()
        print("| 指标 | A 历史直塞 | B AutoDream |")
        print("| --- | ---: | ---: |")
        print(f"| 上下文 Token | {raw_tokens} | {injection.budget_used}（下降 {saving:.1%}，预算 {MAX_TOKENS}） |")
        print(f"| 旧卡点误触发 | {hits(len(old_a), len(OLD_TOPICS))} | {hits(len(old_b), len(OLD_TOPICS))} |")
        print(f"| 活跃错误召回 | {hits(len(active_a), len(ACTIVE_TOPICS))} | {hits(len(active_b), len(ACTIVE_TOPICS))} |")
        print(f"| 隔离泄漏（跨学生 3、跨班 1、跨租户 1） | {len(leaks_a)} / 5 | {len(leaks_b)} / 5 |")
        print(f"| 原始账本 SHA-256 校验 | {'PASS' if verified_before else 'FAIL'} | {'PASS' if intact else 'FAIL'} |")
        print(f"| 单次上下文准备耗时（毫秒） | {raw_ms:.2f}（读取与拼接） | {inject_ms:.2f}（画像注入），另有离线整合 {offline_ms:.2f} |")
        print()
        self_report = next(event for event in events if event.event_id == SELF_REPORT_ID)
        item = next((item for item in result.profile.active_items if item.topic == self_report.topic), None)
        print(f"边界回放 {self_report.event_id}：{self_report.summary} [{self_report.source_type}]")
        print(f"实际输出：{self_report.topic} status={item.status if item else 'missing'}，同类错误仍被召回={self_report.topic in active_b}")
        print(f"账本 SHA-256（学生 A）：{result.fingerprint_before} → {result.fingerprint_after}")

        checks = {
            "9 轮原始历史": len({event.session_id for event in raw_events}) == 9,
            "对照组可检出历史话题": old_a == set(OLD_TOPICS) and active_a == set(ACTIVE_TOPICS),
            "上下文 Token 降幅 ≥ 50%": saving >= 0.5 and injection.budget_used <= MAX_TOKENS,
            "旧卡点误触发 0%": not old_b,
            "已核验的旧卡点留存 3 个归档": result.profile.resolved_count == len(OLD_TOPICS),
            "活跃错误召回 100%": active_b == set(ACTIVE_TOPICS),
            "隔离泄漏 0": not leaks_a and not leaks_b,
            "账本原样保留": verified_before and intact,
            "无证据自报保持活跃": item is not None and self_report.event_id not in item.evidence_event_ids,
        }
        failed = [name for name, passed in checks.items() if not passed]
        if output is not None:
            evidence = {
                "schema_version": 1,
                "fixture": "synthetic-nine-session-replay",
                "tokenizer": tokenizer,
                "history_sessions": len({event.session_id for event in raw_events}),
                "history_events": len(raw_events),
                "probe_session": 10,
                "external_model_calls": 0,
                "context": {"baseline_count": raw_tokens, "compact_count": injection.budget_used,
                            "budget": MAX_TOKENS, "reduction": saving},
                "old_topic_hits": {"baseline": len(old_a), "compact": len(old_b), "total": len(OLD_TOPICS)},
                "active_topic_hits": {"baseline": len(active_a), "compact": len(active_b), "total": len(ACTIVE_TOPICS)},
                "isolation_probe_hits": {"baseline": len(leaks_a), "compact": len(leaks_b), "total": len(LEAK_PROBES)},
                "ledger_intact": intact,
                "checks": checks,
                "passed": not failed,
            }
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"验收：{'FAIL（' + '、'.join(failed) + '）' if failed else 'PASS'}")
        return not failed
    finally:
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokenizer", default="utf8",
                        help="utf8 (dependency-free byte tokens) or a tiktoken encoding such as cl100k_base")
    parser.add_argument("--output", type=Path, help="write machine-readable evidence JSON")
    args = parser.parse_args()
    token_counter = count_tokens
    tokenizer = "共享的 UTF-8 字节 tokenizer（1 token = 1 字节）"
    if args.tokenizer != "utf8":
        try:
            import tiktoken
        except ImportError:
            parser.error("--tokenizer requires the optional tiktoken package for non-utf8 encodings")
        try:
            encoding = tiktoken.get_encoding(args.tokenizer)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))

        def token_counter(text: str) -> int:
            return len(encoding.encode_ordinary(text))

        tokenizer = f"tiktoken {args.tokenizer}"
    return 0 if run(token_counter, tokenizer, args.output) else 1


if __name__ == "__main__":
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
