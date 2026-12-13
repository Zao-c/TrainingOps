from __future__ import annotations
import pytest
from pydantic import ValidationError
from src.generation.models import GenerationRequest, MaterialRef
from src.generation.service import generate_teaching_pack
from src.generation.templates import split_period


def _req(**kw):
    base = dict(
        task_version_id="TV-SYN-001",
        lesson_title="工业机器人离线编程：轨迹示教",
        goal="能按任务书完成单段轨迹示教并说明关键参数。",
        steps=["读取任务书与安全规范", "在仿真环境建立工件坐标系", "示教三点轨迹并回放"],
        materials=[
            MaterialRef(evidence_id="EV-SYN-001", title="任务书（合成）",
                        task_version_id="TV-SYN-001", authorized=True, summary="步骤与安全要求"),
            MaterialRef(evidence_id="EV-SYN-002", title="操作要点（合成）",
                        task_version_id="TV-SYN-001", authorized=True, summary="坐标系建立方法"),
            MaterialRef(evidence_id="EV-SYN-WRONG", title="错误课次资料",
                        task_version_id="TV-OTHER-999", authorized=True, summary="不得引用"),
            MaterialRef(evidence_id="EV-NO-1", title="未授权资料A",
                        task_version_id="TV-SYN-001", authorized=False, summary="不得引用"),
        ],
        class_id="C1-SYN",
        period_minutes=45,
    )
    base.update(kw)
    return GenerationRequest(**base)


def _all_text(res) -> str:
    return (res.task_book_markdown + res.lesson_plan_markdown
            + " ".join(s.title + " " + " ".join(s.bullets) + " " + s.speaker_note
                       for s in res.ppt_outline))


def test_G1_deterministic_pure_function():
    r1 = generate_teaching_pack(_req())
    r2 = generate_teaching_pack(_req())
    assert r1.model_dump_json() == r2.model_dump_json()
    assert r1.needs_human_review is True
    assert "LOCAL SUBSTITUTE" in r1.generator and "not LLM" in r1.generator


def test_G2_only_authorized_current_version_materials_are_used():
    r = generate_teaching_pack(_req())
    assert r.used_evidence_ids == ["EV-SYN-001", "EV-SYN-002"]
    assert set(r.ignored_unauthorized_ids) == {"EV-SYN-WRONG", "EV-NO-1"}
    text = _all_text(r)
    assert "EV-SYN-001" in text and "EV-SYN-002" in text
    assert "EV-SYN-WRONG" not in text and "EV-NO-1" not in text
    assert "错误课次资料" not in text and "未授权资料A" not in text


def test_G3_zero_authorized_evidence_never_fabricates_a_source():
    r = generate_teaching_pack(_req(materials=[
        MaterialRef(evidence_id="EV-NO-9", title="未授权", task_version_id="TV-SYN-001",
                    authorized=False),
    ]))
    assert r.used_evidence_ids == []
    assert r.ignored_unauthorized_ids == ["EV-NO-9"]
    assert "无已授权资料" in _all_text(r)
    assert "不得当作正式教学材料" in r.disclaimer
    assert "EV-NO-9" not in _all_text(r)


def test_G4_task_book_has_required_sections_and_all_steps():
    r = generate_teaching_pack(_req())
    for head in ["## 1. 任务名称", "## 2. 任务目标", "## 3. 适用课次版本与班级",
                 "## 4. 任务步骤", "## 5. 授权资料引用", "## 7. 安全与合规提示"]:
        assert head in r.task_book_markdown
    for step in _req().steps:
        assert step in r.task_book_markdown


def test_G5_lesson_plan_time_split_sums_to_period():
    for m in (4, 5, 10, 45, 90, 480):
        p = split_period(m)
        assert sum(p.values()) == m
        assert all(v >= 1 for v in p.values())
    r = generate_teaching_pack(_req(period_minutes=90))
    assert "合计 90 分钟" in r.lesson_plan_markdown


def test_G6_ppt_outline_structure_and_speaker_notes():
    r = generate_teaching_pack(_req())
    idx = [s.index for s in r.ppt_outline]
    assert idx == list(range(1, len(idx) + 1))
    assert len(r.ppt_outline) == len(_req().steps) + 3
    assert r.ppt_outline[0].title.startswith("封面")
    assert "小结与人工复核" in r.ppt_outline[-1].title
    assert all(s.speaker_note.strip() for s in r.ppt_outline)


def test_G7_no_fabricated_evidence_id_appears_in_outputs():
    r = generate_teaching_pack(_req())
    text = _all_text(r)
    for token in ("EV-SYN-WRONG", "EV-NO-1", "EV-NO-9", "TV-OTHER-999"):
        assert token not in text
    assert "学生自报" in text and "教师核验" in text


def test_G8_strict_schema_rejects_extra_and_bad_ranges():
    with pytest.raises(ValidationError):
        GenerationRequest(**{**_req().model_dump(), "unexpected_field": 1})
    with pytest.raises(ValidationError):
        _req(period_minutes=3)
    with pytest.raises(ValidationError):
        _req(steps=[])
    with pytest.raises(ValidationError):
        MaterialRef(evidence_id="X", title="t", task_version_id="TV-SYN-001",
                    authorized=True, extra_field="no")
