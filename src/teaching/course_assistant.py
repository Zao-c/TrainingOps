"""Chapter-scoped courseware retrieval and authorization for the existing Agent."""
import hashlib
import json
import re

from sqlalchemy import select

from src.contracts import ContractError, FailCode
from src.contracts.class_ids import expand
from src.persistence.models import TaskClaimRow
from src.rag.index import tokenize
from src.tasks.reader import StudentTaskReader
from src.teaching.courseware import _classroom, courseware_sensitive_status

THREAD_PREFIX = "course-assistant:"
QUESTION_WORDS = frozenset(tokenize("本章 这章 请问 请讲 讲解 介绍 解释 怎么 如何 什么 哪些 哪里 具体 课件 资料 一下 刚才 详细 说说"))
FOLLOWUP = {"再讲讲", "具体一点", "展开说说", "刚才这页讲什么", "这页再讲讲"}


def _digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True)
                          .encode("utf-8")).hexdigest()


def quote_answer(query, evidences):
    followup = query.strip().rstrip("?？。！!") in FOLLOWUP
    extracts = []
    for evidence in evidences:
        lines = evidence["context_text"].splitlines()
        extracts.append("\n".join(lines if followup else lines[:2]))
    return "\n\n".join(extracts)


def scoped_thread(ctx, lesson_id, version, thread_id):
    return THREAD_PREFIX + _digest(ctx.tenant_id, ctx.user_id, lesson_id, version, thread_id)


def chapter_context(factory, ctx, lesson_id, *, facts=None, resource_tree=None):
    with factory() as session:
        project, lesson, _ = _classroom(session, ctx, lesson_id)
        version = lesson["task"]["version_id"]
        run = session.scalar(select(TaskClaimRow.training_run_id).where(
            TaskClaimRow.tenant_id == ctx.tenant_id, TaskClaimRow.user_id == ctx.user_id,
            TaskClaimRow.class_id.in_(expand(project.class_id)), TaskClaimRow.task_version_id == version,
        ))
    context = {"lesson_id": lesson_id, "lesson_title": lesson["title"],
               "task_version_id": version, "current_step_index": None,
               "current_step_title": None, "workstation": None, "equipment_name": None}
    if run:
        progress = StudentTaskReader(factory).get_progress(ctx, version)
        if progress["completed_steps"] < progress["total_steps"]:
            step = next((item for item in lesson["task"]["steps"]
                         if item.get("step_no") == progress["current_step"]), None)
            if step:
                context.update(current_step_index=step["step_no"], current_step_title=step["title"])
        if facts is not None and resource_tree is not None:
            context.update(facts.active_booking_context(ctx, version, run, resource_tree))
    return lesson["task"], run or "", context


def _sources(factory, ctx, lesson_id, version=None):
    with factory() as session:
        _, lesson, deck = _classroom(session, ctx, lesson_id)
        actual = lesson["task"]["version_id"]
        if version is not None and actual != version:
            raise ContractError(FailCode.FAIL_NOT_FOUND, "courseware revision changed")
        if deck is None:
            return {}
        entries = {
            ("slide", index): (row["title"], "\n".join((row["lead"], *row["points"])))
            for index, row in enumerate(deck.pages, start=1)
        }
        entries.update({("material", index): (row["title"], row["body"])
                        for index, row in enumerate(deck.materials, start=1)})
        sources = {}
        for (kind, index), (title, content) in entries.items():
            key = "CW-" + _digest(lesson_id, actual, kind, index, title, content)[:32]
            locator = "第 %d 页" % index if kind == "slide" else "配套资料"
            sources[key] = {"chunk_id": key, "lesson_id": lesson_id, "title": title,
                            "locator": locator, "kind": kind, "position": index,
                            "context_text": content, "reason": deck.source,
                            "sensitive_status": courseware_sensitive_status(deck.source)}
        return sources


def read_citation(factory, ctx, lesson_id, key):
    result = _sources(factory, ctx, lesson_id).get(key)
    if result is None:
        raise ContractError(FailCode.FAIL_NOT_FOUND, "courseware citation not found")
    return result


class ChapterRAG:
    """Adapter implementing search + citation readback for the chapter's own deck."""

    answer_citation_k = 2

    def __init__(self, factory, ctx, lesson_id, version, answerer=None, *, current_step=None):
        self.factory, self.ctx, self.lesson_id, self.version = factory, ctx, lesson_id, version
        self.recent = []
        self.last_search = None
        self.retrieved_sources = {}
        self.answerer = answerer
        self.current_step = current_step

    def answer_verified(self, question, evidences):
        if self.answerer is None:
            return None
        claims, meta = self.answerer.select(question, evidences)
        if not claims:
            return {"answer": "DEGRADED · 模型答疑暂不可用，以下为本章课件原文。\n"
                              + quote_answer(question, evidences),
                    "mode": "courseware_extract", "level": "quoted", "model": meta}
        return {"answer": "\n".join(claim["text"] for claim in claims),
                "mode": "courseware_model_extract", "level": "quoted",
                "claims": claims, "model": meta}

    def names_source(self, message):
        question = re.fullmatch(r"(?:请)?(?:解释|介绍|讲解)(.+?)[?？。！!]*", message.strip())
        if question is None:
            return False
        return any(source["title"] == question[1].strip() for source in
                   _sources(self.factory, self.ctx, self.lesson_id, self.version).values())

    def search(self, query, task_version_id, top_k=3, *, current_step=None):
        if task_version_id != self.version:
            raise ContractError(FailCode.FAIL_AUTHZ, "courseware version outside scope")
        sources = _sources(self.factory, self.ctx, self.lesson_id, self.version)
        phrase = query.strip().rstrip("?？。！!")
        tokens = set(tokenize(phrase)) - QUESTION_WORDS
        step_tokens = set(tokenize(current_step or self.current_step or "")) - QUESTION_WORDS
        matches = []
        reason = "no_material" if not sources else "no_match"
        if phrase in FOLLOWUP:
            matches = [sources[key] for key in self.recent if key in sources]
            if not matches:
                reason = "clarify"
        elif sources and len(tokens) < 2:
            reason = "clarify"
        elif sources:
            candidates = []
            for source in sources.values():
                title_tokens = set(tokenize(source["title"]))
                body_tokens = set(tokenize(source["context_text"]))
                matched = tokens & (title_tokens | body_tokens)
                if len(matched) >= 2 and len(matched) * 4 >= len(tokens):
                    score = len(matched) + 2 * len(tokens & title_tokens)
                    score += len(step_tokens & (title_tokens | body_tokens))
                    score += len(step_tokens & title_tokens)
                    candidates.append((score, source))
            if candidates:
                best = max(score for score, _ in candidates)
                matches = [source for score, source in candidates if score == best]
                if len(matches) != 1:
                    matches = []
                    reason = "clarify"
        matches = matches[:min(top_k, self.answer_citation_k)]
        self.retrieved_sources.update((source["chunk_id"], source) for source in matches)
        self.last_search = {"rag_provenance": matches}
        return {"task_version_id": task_version_id, "query": query, "citations": matches,
                "resolved": bool(matches), "reason": None if matches else reason}

    def verify_citations(self, ids):
        sources = _sources(self.factory, self.ctx, self.lesson_id, self.version)
        return {"all_resolved": bool(ids) and all(key in sources for key in ids), "checked": len(ids)}
