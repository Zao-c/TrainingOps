from __future__ import annotations
from typing import List
from .models import GenerationRequest, GenerationResult, MaterialRef
from .templates import build_task_book, build_lesson_plan, build_ppt_outline

GENERATOR_ID = "deterministic-rule-v0.1 (LOCAL SUBSTITUTE, not LLM)"
DISCLAIMER_OK = (
    "说明：本内容由确定性规则依据合成课次信息生成，属教学草稿；"
    "需授课教师人工复核后方可使用，不得冒充已批准教学材料。"
)
DISCLAIMER_NO_EVIDENCE = (
    "说明：本次未提供任何已授权资料依据，输出仅为结构骨架，"
    "不得当作正式教学材料或引用来源；需教师人工补充并复核。"
)


def _select_materials(req: GenerationRequest):
    """仅保留 authorized=True 且 task_version_id 与请求一致的资料；去重、忽略其余。"""
    used: List[MaterialRef] = []
    ignored: List[str] = []
    seen = set()
    for m in req.materials:
        ok = bool(m.authorized) and m.task_version_id == req.task_version_id
        if not ok:
            if m.evidence_id not in seen:
                ignored.append(m.evidence_id)
                seen.add(m.evidence_id)
            continue
        if m.evidence_id in seen:
            continue
        seen.add(m.evidence_id)
        used.append(m)
    return used, ignored


def generate_teaching_pack(req: GenerationRequest) -> GenerationResult:
    """纯函数：相同输入必得相同输出；不读文件、不联网、不调用模型、不写数据库。"""
    used, ignored = _select_materials(req)
    used_ids = [m.evidence_id for m in used]
    disclaimer = DISCLAIMER_OK if used else DISCLAIMER_NO_EVIDENCE
    return GenerationResult(
        task_version_id=req.task_version_id,
        lesson_title=req.lesson_title,
        task_book_markdown=build_task_book(req, used, disclaimer),
        lesson_plan_markdown=build_lesson_plan(req, used, disclaimer),
        ppt_outline=build_ppt_outline(req, used, disclaimer),
        used_evidence_ids=used_ids,
        ignored_unauthorized_ids=ignored,
        needs_human_review=True,
        generator=GENERATOR_ID,
        disclaimer=disclaimer,
    )
