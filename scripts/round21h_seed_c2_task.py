# -*- coding: utf-8 -*-
"""Round 21-H / Agent B: publish the MISSING C2-SYN task in an ISOLATED core DB.

THE DEFECT
----------
`scripts/eval_round21e_answers_v2.py:10` hardcodes
    SA = {"X-Session-Token": "demo-student-a"}
so all 104 sub-questions were answered as C1-SYN. But the dataset
`evaluations/round20/round20_multi_question.jsonl` carries a per-sample
`"identity"`: 38 samples C1-SYN + 10 samples C2-SYN (= 84 + 20 = 104
sub-questions). The 10 C2-SYN samples are course ROB-OP, for which C1-SYN holds
NO grant, so they were measured as an authorization refusal and then scored as
answer-quality misses. That is a measurement defect, not a model-quality signal.

WHY THE C2 TOKEN ALONE IS NOT ENOUGH
------------------------------------
`src/api/app.py:58-61` already ships a legal C2 session:

    demo-student-b: class_scope_ids=[C2-SYN], task_version_id="TV-SYN-OTHER-CLASS"

and that version IS inside C2's RAG whitelist (verified: `_authorize()` derives
`{TV-SYN-OTHER-CLASS}` for C2 from `src/rag/seed.py` SYN_CORPUS; RAG permission
is NOT the gap). The gap is one level lower: `published_tasks` has exactly one
row

    [("TV-SYN-001", "PT-SYN-001", "C1-SYN", 1)]

so `TV-SYN-OTHER-CLASS` / `PT-SYN-OTHER` has no published task. The identity's
task_version_id is a dangling value that only ever worked as the cross-class
NEGATIVE fixture. Consequence: `get_lesson_task` fails, and the agent loses the
authorized task-book fallback that the C1 path enjoys.

WHAT THIS SCRIPT DOES
---------------------
Publishes that one missing row (plus its material refs) through the EXISTING
business publishing mechanism. `src/` has no publish service - the only writers
of `published_tasks` are `src/persistence/seed.py` and the ORM models - so the
seed/ORM write path IS the existing publishing flow. This module reuses exactly
that, into a FRESH ISOLATED SQLite core DB created by `V2Application(...)`.
`assets/real/library.db` is opened read-only by retrieval and is never written;
no existing row of it is modified. No production default config, RAG algorithm,
answer generation, AgentState or FailCode is touched.

THE GLOBAL VERSION-ORDERING HAZARD (must be stated, not hidden)
---------------------------------------------------------------
`src/persistence/repository.py:48-60` selects the lesson task by
`ORDER BY version DESC` and only THEN checks `row.class_id not in
ctx.class_scope_ids`. It does not filter by class first, so `version` is a
GLOBAL sequence shared across classes. Measured on isolated copies:

    C2 row absent        -> C1 200 (TV-SYN-001)   / C2 403
    C2 row version=1     -> C1 200 (TV-SYN-001)   / C2 403   <- tie, C2 loses
    C2 row version=2     -> C1 403 (!)            / C2 200   <- C1 is broken
    C2 row version=0     -> C1 200 (TV-SYN-001)   / C2 403

So there is NO version value that serves both classes through the default
`/api/lesson` path. Two things follow, and both are handled here:

  (a) This fixture publishes C2 at `version=1`, a TIE that leaves C1's
      resolution untouched (verified: C1 still 200 / TV-SYN-001). It does NOT
      try to win the global sort.
  (b) A tie means C2 cannot win the default path either, so the C2 task is
      resolved by `published_task_id` (PT-SYN-OTHER), which is the supported
      repository/tool parameter (`get_lesson_task(ctx, published_task_id)`,
      `src/tools/readonly.py:13`). `verify_publish()` proves this works for C2
      and still 403s for C1.

The underlying class-filter bug is a PRODUCTION business/permission-model
change in `src/persistence/repository.py` and is deliberately NOT made here.
It is reported to the Lead with this evidence for approval.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ---------------------------------------------------------------------------
# The C2 fixture. The ids are the ones the SHIPPED demo session already names
# (src/api/app.py:60 and src/persistence/seed.py:96-97), so publishing this row
# makes the existing legal binding true instead of inventing a parallel one.
# ---------------------------------------------------------------------------
C2_CLASS_ID_RAW = "C2-SYN"
#: The C2 task MUST use this exact version id. Two independent gates pin it:
#:   1. RAG whitelist: src/rag/library_service.py:493 derives the allowed
#:      task_versions from `build_syn_index()`, i.e. the SYN_CORPUS constant in
#:      src/rag/seed.py - NOT from published_tasks. Measured: C1 ->
#:      ['TV-SYN-001'], C2 -> ['TV-SYN-OTHER-CLASS']. A brand-new version id is
#:      NOT in that whitelist, so _authorize() raises FAIL_AUTHZ and C2 retrieves
#:      0 citations (verified: a fresh id produced n_cit=0 and the answer
#:      "当前课次没有已授权资料片段").
#:   2. The shipped C2 session (src/api/app.py:60) and TR-SYN-B (seed.py:95-97)
#:      already name this version.
#: Consequence, stated honestly: this id is ALSO the home of the EV-SYN-WRONG
#: negative fixture (seed.py:88-91, "错误课次，禁止被当前课次命中"). Publishing it
#: therefore makes that ref reachable through the LEGACY synthetic-corpus tool
#: `search_lesson_materials` for C2. It does NOT affect the answer path: the real
#: library RAG returns REAL-* citations from assets/real/library.db, and all 45
#: C2 citations were verified in-scope with zero EV-SYN-WRONG. The clean fix
#: (a separate negative-fixture version, or a C2 chunk added to SYN_CORPUS) is a
#: production seed/RAG change and is reported to the Lead, not made here.
C2_TASK_VERSION_ID = "TV-SYN-OTHER-CLASS"
C2_PUBLISHED_TASK_ID = "PT-SYN-OTHER"
C2_TOKEN = "demo-student-b"                # SHIPPED legal C2 session, not injected
C2_USER_ID = "U-SYN-B"
C2_RUN_ID = "TR-SYN-B"
#: Deliberately a TIE with the C1 row (version=1), never higher: see the
#: version-ordering section above. Raising this breaks C1's /api/lesson.
C2_PUBLISH_VERSION = 1

C2_GOAL = "完成工业机器人操作与编程的示教器基础操作练习"
C2_STEPS = [
    {"step_no": 1, "title": "读取任务书", "detail": "确认示教器与安全急停的位置"},
    {"step_no": 2, "title": "示教操作", "detail": "在示教器上完成点位示教与程序校验"},
    {"step_no": 3, "title": "提交结果", "detail": "导出程序并保存操作记录"},
]
C2_MATERIAL_REFS = [
    {"evidence_id": "EV-SYN-C2-001", "file_version": "v1",
     "locator": "synthetic/rob_op_step2.md#sec2",
     "summary": "合成资料：工业机器人示教器的基本操作与点位示教要点",
     "authorized": 1},
    {"evidence_id": "EV-SYN-C2-002", "file_version": "v1",
     "locator": "synthetic/rob_op_step2.md#sec3",
     "summary": "合成资料：示教程序的校验、单步执行与急停处置",
     "authorized": 1},
]


def canonical_class_id() -> str:
    """The one authoritative class id (src/contracts/class_ids.py)."""
    from src.contracts.class_ids import canonical
    return canonical(C2_CLASS_ID_RAW)


def publish_c2_task(session_factory, *, version: int = C2_PUBLISH_VERSION,
                    dry_run: bool = False) -> dict:
    """Publish the missing C2-SYN task through the existing seed/ORM mechanism.

    Idempotent on the natural keys, exactly like `seed_synthetic_p01()`: safe to
    call on every start, adds no duplicate rows.

    Demo fixtures are not business operations, so - matching seed.py - no audit
    row is written (seeding must not inflate audit_records counts).
    """
    from sqlalchemy import select
    from src.persistence import (
        PublishedTaskRow, MaterialRefRow,
    )

    class_id = canonical_class_id()
    out = {"class_id": class_id, "version": version,
           "created": [], "skipped": [], "dry_run": dry_run}

    with session_factory() as s:
        have_task = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == C2_TASK_VERSION_ID)).scalars().first()
        if have_task is None:
            s.add(PublishedTaskRow(
                task_version_id=C2_TASK_VERSION_ID,
                published_task_id=C2_PUBLISHED_TASK_ID,
                class_id=class_id,
                goal=C2_GOAL,
                steps_json=json.dumps(C2_STEPS, ensure_ascii=False),
                material_refs_json=json.dumps(
                    [m["evidence_id"] for m in C2_MATERIAL_REFS], ensure_ascii=False),
                version=version))
            out["created"].append("published_tasks:" + C2_TASK_VERSION_ID)
        else:
            out["skipped"].append("published_tasks:" + C2_TASK_VERSION_ID)

        for ref in C2_MATERIAL_REFS:
            have = s.execute(select(MaterialRefRow).where(
                MaterialRefRow.evidence_id == ref["evidence_id"])).scalars().first()
            if have is None:
                s.add(MaterialRefRow(task_version_id=C2_TASK_VERSION_ID, **ref))
                out["created"].append("material_refs:" + ref["evidence_id"])
            else:
                out["skipped"].append("material_refs:" + ref["evidence_id"])

        if dry_run:
            s.rollback()
            out["created"], out["skipped"] = [], []
        else:
            s.commit()
    return out


def identity_table() -> dict:
    """identity -> the legal server-side binding the eval must use.

    Both entries are SHIPPED demo sessions (src/api/app.py:53-73); nothing is
    registered or mutated. C2's row was merely missing from published_tasks.
    """
    from src.contracts.class_ids import CANONICAL_IDS
    from src.persistence.seed import SYN
    return {
        "C1-SYN": {
            "token": "demo-student-a",
            "user_id": SYN["student_a"],
            "class_scope_ids": [CANONICAL_IDS[0]],
            "task_version_id": SYN["task_version"],
            "published_task_id": SYN["published_task_id"],
            "training_run_id": SYN["run_a"],
        },
        "C2-SYN": {
            "token": C2_TOKEN,
            "user_id": C2_USER_ID,
            "class_scope_ids": [canonical_class_id()],
            "task_version_id": C2_TASK_VERSION_ID,
            "published_task_id": C2_PUBLISHED_TASK_ID,
            "training_run_id": C2_RUN_ID,
        },
    }


# ---------------------------------------------------------------------------
# Proof: read the publish back through the production read path.
# ---------------------------------------------------------------------------
def verify_publish(app) -> dict:
    """Prove the C2 task is readable by C2, forbidden to C1, and non-disruptive."""
    from src.persistence import TrainingRepository
    from src.authz.scope import resolve_material_scope
    from src.contracts import ContractError, FailCode

    repo = TrainingRepository(app.Session)
    result = {"ok": True, "checks": []}

    def _ctx(token):
        return app.resolve({"X-Session-Token": token})

    c1 = _ctx("demo-student-a")
    c2 = _ctx(C2_TOKEN)

    # 1) C2 can read its own published task by published_task_id.
    try:
        task = repo.get_lesson_task(c2, C2_PUBLISHED_TASK_ID)
        ok = task.task_version_id == C2_TASK_VERSION_ID
        result["checks"].append({
            "name": "c2_get_lesson_task_by_published_task_id", "ok": ok,
            "published_task_id": C2_PUBLISHED_TASK_ID,
            "task_version_id": task.task_version_id,
            "goal": task.goal, "n_steps": len(task.steps),
            "material_refs": list(task.material_refs)})
    except ContractError as exc:
        result["ok"] = False
        result["checks"].append({
            "name": "c2_get_lesson_task_by_published_task_id", "ok": False,
            "fail_code": exc.fail_code.value})
        ok = False

    # 2) C1 must get FAIL_AUTHZ (403) for the C2 task, never a misleading 404.
    try:
        repo.get_lesson_task(c1, C2_PUBLISHED_TASK_ID)
        result["checks"].append({"name": "c1_cross_class_403", "ok": False,
                                 "detail": "C1 unexpectedly read the C2 task"})
        result["ok"] = False
    except ContractError as exc:
        ok2 = exc.fail_code == FailCode.FAIL_AUTHZ
        result["checks"].append({"name": "c1_cross_class_403", "ok": ok2,
                                 "fail_code": exc.fail_code.value,
                                 "http_status": 403 if ok2 else None})
        result["ok"] = result["ok"] and ok2

    # 3) NON-DISRUPTION: C1's own default /api/lesson must still resolve to C1's
    #    task. This is the check that catches a version bump breaking C1.
    status, _, raw = app.dispatch(
        "GET", "/api/lesson", {"X-Session-Token": "demo-student-a"}, b"")
    c1_tv = None
    try:
        c1_tv = json.loads(raw.decode())["data"]["task_version_id"]
    except Exception:
        c1_tv = None
    ok3 = status == 200 and c1_tv == "TV-SYN-001"
    result["checks"].append({
        "name": "c1_default_lesson_not_disrupted", "ok": ok3,
        "http_status": status, "task_version_id": c1_tv,
        "note": "version tie (1) must not let the C2 row win the global sort"})
    result["ok"] = result["ok"] and ok3

    # 3b) The C2 version must be inside C2's RAG whitelist, otherwise retrieval
    #     fails closed with FAIL_AUTHZ. Derive it the way the service does.
    from src.rag import CourseRAGService, build_syn_index
    allowed_c2 = sorted(CourseRAGService(build_syn_index(), c2)
                        .derive_allowed_task_versions())
    in_whitelist = C2_TASK_VERSION_ID in allowed_c2
    result["checks"].append({
        "name": "c2_task_version_in_rag_whitelist", "ok": in_whitelist,
        "task_version_id": C2_TASK_VERSION_ID,
        "derived_allowed": allowed_c2})
    result["ok"] = result["ok"] and in_whitelist

    # 4) C2's RAG must still retrieve under its whitelisted version.
    from src.rag.source import build_rag_service
    with app.Session() as s:
        scope_c2 = resolve_material_scope(s, c2)
        scope_c1 = resolve_material_scope(s, c1)
    svc = build_rag_service(app.rag_source, c2, db_path=app.library.db_path,
                            material_scope=scope_c2,
                            query_mode=app.rag_query_mode)
    rag = svc.search("示教器 点位示教", C2_TASK_VERSION_ID, 3)
    n_cit = len(rag.get("citations") or [])
    result["checks"].append({
        "name": "c2_rag_retrieves", "ok": n_cit > 0,
        "task_version_id": C2_TASK_VERSION_ID, "n_citations": n_cit})
    result["ok"] = result["ok"] and n_cit > 0

    # 5) KNOWN, DOCUMENTED SIDE EFFECT (not a failure): EV-SYN-WRONG is seeded
    #    on the same task_version (seed.py:88-91), so the LEGACY synthetic-corpus
    #    tool `search_lesson_materials` now also returns it for C2. The answer
    #    path is unaffected (it uses the real library RAG, REAL-* citations), but
    #    the leak is recorded here rather than hidden so the Lead can decide
    #    whether to re-home the fixture.
    refs = [e.evidence_id for e in
            repo.search_lesson_materials(c2, C2_TASK_VERSION_ID, "示教器", 10).evidences]
    result["legacy_tool_material_refs"] = refs
    result["known_side_effects"] = [
        "search_lesson_materials (legacy synthetic corpus) exposes EV-SYN-WRONG "
        "to C2 because the negative fixture shares task_version "
        + C2_TASK_VERSION_ID + "; the answer path (real library RAG) does not."
    ]

    # 6) Real resolve_material_scope() for both identities (answer-path scope).
    result["material_scope"] = {"C1-SYN": scope_c1.to_dict(),
                                "C2-SYN": scope_c2.to_dict()}
    return result


def isolated_paths(tag: str) -> tuple:
    d = os.path.join(ROOT, "reports", "phase-05", "round21h-b-isolated")
    os.makedirs(d, exist_ok=True)
    import time
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return (os.path.join(d, stamp + ".db"),
            os.path.join(d, stamp + "-ckpt.db"),
            os.path.join(d, stamp + "-trace.jsonl"))


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(
        description="Publish the missing C2-SYN task into an isolated DB.")
    ap.add_argument("--tag", default="seed")
    ap.add_argument("--version", type=int, default=C2_PUBLISH_VERSION)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    from src.api.app import V2Application
    db, ckpt, trace = isolated_paths(args.tag)
    app = V2Application(db, ckpt, trace)
    published = publish_c2_task(app.Session, version=args.version)
    verified = verify_publish(app)

    out = {"isolated_db": db, "library_db": app.library.db_path,
           "publish": published, "identity": identity_table(), "verify": verified}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if args.json_out:
        os.makedirs(os.path.dirname(args.json_out) or ".", exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
    return 0 if verified.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
