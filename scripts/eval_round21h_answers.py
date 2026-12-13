# -*- coding: utf-8 -*-
"""Round 21-H answer eval: route EVERY sample through its OWN legal identity.

WHY (defect this replaces)
--------------------------
`scripts/eval_round21e_answers_v2.py:10` hardcodes
    SA = {"X-Session-Token": "demo-student-a"}
so all 104 sub-questions were answered as C1-SYN. The dataset
`evaluations/round20/round20_multi_question.jsonl` carries a per-sample
`"identity"` field (38 samples C1-SYN, 10 samples C2-SYN = 84 + 20 = 104
sub-questions), and the 10 C2-SYN samples are course ROB-OP, which C1-SYN has
NO grant for. Asking them as C1-SYN measures "this student is not authorised"
and then scores it as an answer-quality miss. That is a measurement defect.

WHAT THIS SCRIPT DOES DIFFERENTLY
---------------------------------
1. Each sample is answered with the identity it declares:
       C1-SYN -> demo-student-a   (shipped demo session, TV-SYN-001 / PT-SYN-001)
       C2-SYN -> demo-student-b   (shipped demo session, TV-SYN-OTHER-CLASS /
                                   PT-SYN-OTHER; the task row it named was
                                   missing and is published by the seed script)
   There is no shared `SA` constant and no fallback: an unknown identity is a
   hard error, never a silent downgrade to C1 (that would be a fake split).
2. The C2 identity is backed by a task published through the existing
   seed/ORM publishing mechanism into an ISOLATED core DB
   (`scripts/round21h_seed_c2_task.py`). `assets/real/library.db` is never
   written. The C2 token is NOT injected: `demo-student-b` is already a legal
   shipped session (src/api/app.py:58-61) whose task_version_id pointed at a
   `published_tasks` row that did not exist. Publishing that row makes the
   existing binding true; no identity table is mutated.
3. The task is resolved by `published_task_id` through the production
   repository (`get_lesson_task(ctx, published_task_id)`, the supported
   parameter). That is deliberate: `get_lesson_task` sorts ALL classes by a
   shared global `version` and only then checks class scope, so no version value
   can serve both classes through the default path (C1 breaks at version>=2,
   C2 never resolves at version<=1). See the seed script docstring.
4. Per sample it persists, from REAL calls (no hand-built values):
       sample_id / identity / class_scope_ids / task_version_id /
       published_task_id / material_scope / original question
   `material_scope` comes from `src.authz.scope.resolve_material_scope(session,
   ctx)` on the same session the request is served from.

KNOWN SIDE EFFECT (inherited from the fixture, not from this script)
--------------------------------------------------------------------
The C2 version id is pinned to "TV-SYN-OTHER-CLASS" by the RAG whitelist in
src/rag/seed.py SYN_CORPUS (a fresh id is NOT whitelisted -> FAIL_AUTHZ -> zero
citations). That version is also where the EV-SYN-WRONG negative fixture lives,
so the LEGACY synthetic-corpus tool `search_lesson_materials` also returns it for
C2. The answer path measured here uses the real library RAG (REAL-* citations),
and all C2 citations were verified in-scope with zero EV-SYN-WRONG.

SCORING IS UNCHANGED
--------------------
`strip_sources` / `classify` / `support_overlap` / `gt_context` are imported
from `eval_round21e_answers_v2` so the five-level classification and the GT
support metric are byte-for-byte the same definitions as the round-21-E
baseline. Only identity routing + provenance capture are new, so the two
numbers stay comparable.

USAGE
-----
    .venv/Scripts/python.exe scripts/eval_round21h_answers.py                 # full
    .venv/Scripts/python.exe scripts/eval_round21h_answers.py --stride 6      # mixed smoke
    V2_RAG_ANSWER_MODE=grounded .venv/Scripts/python.exe scripts/eval_round21h_answers.py

--stride N samples every N-th SUB-QUESTION instead of taking a prefix, so a
small run still contains BOTH classes (the dataset is ordered by sample and its
first 38 samples are all C1-SYN; a plain --limit would only exercise C1).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
from collections import Counter
from typing import Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts import round21h_seed_c2_task as SEED  # noqa: E402
from scripts.eval_round21e_answers_v2 import (  # noqa: E402
    classify, strip_sources, support_overlap,
)

DATA = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")
ISOLATED = os.path.join(ROOT, "reports", "phase-05", "round21h-b-isolated")
OUT_DIR = os.path.join(ROOT, "reports", "phase-05")


# ---------------------------------------------------------------------------
# Dataset loading: identity is a first-class field, not an afterthought.
# ---------------------------------------------------------------------------
def load_samples(path: str = DATA) -> list:
    """Every sub-question carries the identity of the sample it came from."""
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            s = json.loads(line)
            ident = list(s.get("identity") or [])
            if len(ident) != 1:
                raise SystemExit(
                    "sample %r has identity=%r; expected exactly one class id"
                    % (s.get("id"), ident))
            class_id = ident[0]
            for sub in s.get("subs") or []:
                q = sub.get("sub_query")
                if not q:
                    continue
                out.append({
                    "sample_id": s["id"],
                    "sub_id": sub.get("sub_id"),
                    "identity": class_id,
                    "q": q,
                    "query": s.get("query") or "",
                    "course_code": s.get("course_code") or "",
                    "answerable": bool(sub.get("expected_answerable")),
                    "gt": list(sub.get("expected_evidence") or []),
                })
    return out


def route_identity(class_id: str, table: dict) -> dict:
    """Map a dataset identity to a legal server-side session. No fallback."""
    entry = table.get(class_id)
    if entry is None:
        raise SystemExit(
            "no legal test identity configured for %r; refusing to fall back to "
            "another class (a shared identity is exactly the defect being fixed)"
            % class_id)
    return entry


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
def make_app(tag: str, use_rag: Optional[bool] = None):
    """Build the app exactly like the round-21-E baseline.

    `use_rag` must stay **None** for a comparable run: `src/api/app.py` treats
    the legacy switch as "True -> synthetic corpus (CH-SYN-*), False -> none,
    unset -> the real teaching library". Passing True here would silently
    switch retrieval away from assets/real/library.db, which is NOT the
    baseline behaviour (it returns zero real citations).
    """
    from src.api.app import V2Application
    os.makedirs(ISOLATED, exist_ok=True)
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(
        os.path.join(ISOLATED, stamp + ".db"),
        os.path.join(ISOLATED, stamp + "-ckpt.db"),
        os.path.join(ISOLATED, stamp + "-trace.jsonl"),
        use_rag=use_rag,
    )


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])


def turn(url, msg, token, timeout=180):
    """One agent turn, authenticated as `token` (never a module-level constant)."""
    import urllib.request
    tid = "e2h-%d" % int(time.time() * 1000000)
    data = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(
        url + "/api/agent/turn", data=data,
        headers={"Content-Type": "application/json", "X-Session-Token": token},
        method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode())
    return body, (time.perf_counter() - t0) * 1000.0


# ---------------------------------------------------------------------------
# Provenance: everything below comes from real calls.
# ---------------------------------------------------------------------------
def capture_bindings(app, table: dict) -> dict:
    """Resolve each identity's ctx + REAL material scope + real task row.

    Everything here is a real call: the identity comes from the server-side
    session table, the scope from `resolve_material_scope()`, and the task from
    the production repository (the same function the agent's tool uses).
    """
    from sqlalchemy import select
    from src.authz.scope import resolve_material_scope
    from src.persistence import PublishedTaskRow, TrainingRepository

    repo = TrainingRepository(app.Session)
    bindings = {}
    with app.Session() as session:
        for class_id, entry in table.items():
            ctx = app.resolve({"X-Session-Token": entry["token"]})
            scope = resolve_material_scope(session, ctx)
            row = session.execute(
                select(PublishedTaskRow).where(
                    PublishedTaskRow.published_task_id == entry["published_task_id"])
            ).scalars().first()
            # Resolve through the production read path, by published_task_id.
            # This is the supported parameter (src/tools/readonly.py:13) and it
            # sidesteps the global version sort in get_lesson_task, which is
            # shared across classes and cannot serve both at once.
            resolved_tv = None
            resolve_error = None
            try:
                resolved_tv = repo.get_lesson_task(
                    ctx, entry["published_task_id"]).task_version_id
            except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
                resolve_error = "%s: %s" % (type(exc).__name__, exc)
            bindings[class_id] = {
                "identity": class_id,
                "token": entry["token"],
                "user_id": ctx.user_id,
                "class_scope_ids": list(ctx.class_scope_ids),
                "task_version_id": entry["task_version_id"],
                "published_task_id": entry["published_task_id"],
                "training_run_id": entry["training_run_id"],
                "material_scope": scope.to_dict(),
                "resolved_task_version_id": resolved_tv,
                "resolve_error": resolve_error,
                # Proof the task binding is legal, not invented: the published
                # row exists AND its class is inside the identity's scope.
                "published_task_row": None if row is None else {
                    "task_version_id": row.task_version_id,
                    "published_task_id": row.published_task_id,
                    "class_id": row.class_id,
                    "version": row.version,
                },
                "task_owned_by_scope": bool(
                    row is not None and row.class_id in ctx.class_scope_ids),
            }
    return bindings


def assert_split_is_real(samples, bindings) -> None:
    """Fail loudly rather than produce a fake 'per-identity' run."""
    per_ident = Counter(s["identity"] for s in samples)
    if len(per_ident) < 2:
        raise SystemExit(
            "dataset only exercises %d identity/identities %r; a per-identity "
            "run needs at least two" % (len(per_ident), dict(per_ident)))
    for class_id, b in bindings.items():
        if not b["task_owned_by_scope"]:
            raise SystemExit(
                "identity %s is bound to task_version %s which is NOT owned by "
                "its class scope %r - that binding is not legal"
                % (class_id, b["task_version_id"], b["class_scope_ids"]))
        if b["resolved_task_version_id"] != b["task_version_id"]:
            raise SystemExit(
                "identity %s could not resolve published_task_id %s to %s "
                "(got %r, error=%r) - the task is not legally readable"
                % (class_id, b["published_task_id"], b["task_version_id"],
                   b["resolved_task_version_id"], b["resolve_error"]))
    tokens = {b["token"] for b in bindings.values()}
    if len(tokens) != len(bindings):
        raise SystemExit("two identities share one token: %r" % sorted(tokens))


# ---------------------------------------------------------------------------
def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(
        description="Round 21-H eval: per-sample legal identity routing.")
    ap.add_argument("--tag", default="v1")
    ap.add_argument("--limit", type=int, default=0,
                    help="only the first N sub-questions (smoke test). NOTE: the "
                         "dataset is ordered by sample and the first 38 samples are "
                         "ALL C1-SYN, so a small --limit exercises one class only and "
                         "trips the two-identity guard. Use --stride for a mixed "
                         "smoke run.")
    ap.add_argument("--stride", type=int, default=0,
                    help="sample every N-th sub-question (keeps both classes in a "
                         "small smoke run)")
    ap.add_argument("--data", default=DATA)
    ap.add_argument("--no-rag", action="store_true", help="ablation: rag_source=none")
    args = ap.parse_args()

    samples = load_samples(args.data)
    if args.stride and args.stride > 1:
        samples = samples[::args.stride]
    if args.limit:
        samples = samples[:args.limit]

    # None = the real teaching library (baseline); False only for the ablation.
    app = make_app("r21h-" + args.tag,
                   use_rag=False if args.no_rag else None)
    # Publish the legal C2 task through the existing seed/ORM mechanism into
    # THIS isolated DB, then register the C2 token for this process only.
    publish = SEED.publish_c2_task(app.Session)
    # NOTHING is injected here. demo-student-b is a SHIPPED legal C2 session
    # (src/api/app.py:58-61) and DEMO_SESSIONS is never mutated; the only thing
    # that was missing was its published_tasks row, which publish_c2_task() has
    # just created in THIS isolated DB.
    table = SEED.identity_table()
    bindings = capture_bindings(app, table)
    assert_split_is_real(samples, bindings)

    srv, url = serve(app)
    rows = []
    try:
        for i, s in enumerate(samples):
            entry = route_identity(s["identity"], table)
            b = bindings[s["identity"]]
            try:
                body, ms = turn(url, s["q"], entry["token"])
            except Exception as exc:
                rows.append(dict(s, answer="", cls="ERROR", n_cit=0, latency_ms=0,
                                 error=type(exc).__name__,
                                 token=entry["token"],
                                 class_scope_ids=b["class_scope_ids"],
                                 task_version_id=b["task_version_id"],
                                 published_task_id=b["published_task_id"],
                                 material_scope=b["material_scope"]))
                continue
            ans = str(body.get("answer") or "")
            cits = body.get("rag_citations") or []
            rows.append(dict(
                s,
                answer=ans,
                cls=classify(ans),
                n_cit=len(cits),
                latency_ms=round(ms, 1),
                body=strip_sources(ans),
                support=(support_overlap(ans, s["gt"]) if s["answerable"] else None),
                citation_ids=[c.get("chunk_id") for c in cits if isinstance(c, dict)],
                # --- provenance, from real calls ---
                token=entry["token"],
                class_scope_ids=b["class_scope_ids"],
                task_version_id=b["task_version_id"],
                published_task_id=b["published_task_id"],
                material_scope=b["material_scope"],
            ))
            if (i + 1) % 10 == 0:
                print("  ...%d/%d" % (i + 1, len(samples)), flush=True)
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    ok = [r for r in rows if "error" not in r]
    ans_rows = [r for r in rows if r["answerable"] and "error" not in r]

    def _rate(num, den):
        return dict(value=round(num / den, 4) if den else None,
                    numerator=num, denominator=den)

    per_ident = {}
    for class_id in sorted({r["identity"] for r in rows}):
        sub = [r for r in rows if r["identity"] == class_id]
        sub_ans = [r for r in sub if r["answerable"] and "error" not in r]
        per_ident[class_id] = dict(
            n_subs=len(sub),
            n_answerable=len(sub_ans),
            class_scope_ids=bindings[class_id]["class_scope_ids"],
            task_version_id=bindings[class_id]["task_version_id"],
            published_task_id=bindings[class_id]["published_task_id"],
            material_scope=bindings[class_id]["material_scope"],
            grounded_answer_rate=_rate(
                sum(1 for r in sub_ans if r["cls"] == "L2_GROUNDED_CORRECT"),
                len(sub_ans)),
            gt_support_rate=_rate(
                sum(1 for r in sub_ans
                    if r.get("support") and r["support"].get("supported")),
                len(sub_ans)),
            errors=sum(1 for r in sub if "error" in r),
        )

    dist = Counter(r["cls"] for r in rows)
    lat = [r["latency_ms"] for r in ok]
    total_cit = sum(r["n_cit"] for r in ok)
    out = dict(
        tag=args.tag,
        dataset=os.path.relpath(args.data, ROOT),
        isolated_db=app.db_path,
        library_db=app.library.db_path,
        rag_source=app.rag_source,
        # The two headline numbers, now measured on legally-served samples.
        n_subs=len(rows),
        n_answerable=len(ans_rows),
        identity_distribution=dict(Counter(r["identity"] for r in rows)),
        identity_bindings=bindings,
        publish=publish,
        class_distribution_all=dict(dist),
        class_distribution_answerable=dict(Counter(r["cls"] for r in ans_rows)),
        grounded_answer_rate=_rate(
            sum(1 for r in ans_rows if r["cls"] == "L2_GROUNDED_CORRECT"),
            len(ans_rows)),
        gt_support_rate=_rate(
            sum(1 for r in ans_rows
                if r.get("support") and r["support"].get("supported")),
            len(ans_rows)),
        unsupported_certain=sum(
            1 for r in rows if r["cls"] == "L4_UNSUPPORTED_CERTAIN"),
        avg_citations=dict(
            over_answerable=round(total_cit / len(ans_rows), 4) if ans_rows else None,
            over_all=round(total_cit / len(rows), 4) if rows else None,
            total=total_cit),
        latency_ms=dict(
            p50=round(statistics.median(lat), 1) if lat else None, n=len(lat)),
        per_identity=per_ident,
        rows=rows,
    )

    os.makedirs(OUT_DIR, exist_ok=True)
    out_path = os.path.join(OUT_DIR, "round21h-b-answers-%s.json" % args.tag)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)

    print()
    print("=== 身份分布（每个子问题按自身 identity 选身份）===")
    for k, v in out["identity_distribution"].items():
        print("  %-10s %d 子问题" % (k, v))
    print("=== 五级分布（全部 %d）===" % len(rows))
    for k in ("L0_CITATION_ONLY", "L1_PARTIAL", "L2_GROUNDED_CORRECT",
              "L3_GAP_ABSTAIN", "L4_UNSUPPORTED_CERTAIN", "ERROR"):
        print("  %-24s %d" % (k, dist.get(k, 0)))
    print("=== 有答案 %d ===" % len(ans_rows))
    for k, v in sorted(out["class_distribution_answerable"].items()):
        print("  %-24s %d" % (k, v))
    print("grounded_answer_rate = %d/%d = %s" % (
        out["grounded_answer_rate"]["numerator"],
        out["grounded_answer_rate"]["denominator"],
        out["grounded_answer_rate"]["value"]))
    print("gt_support_rate      = %d/%d = %s" % (
        out["gt_support_rate"]["numerator"],
        out["gt_support_rate"]["denominator"],
        out["gt_support_rate"]["value"]))
    print("=== 分班 ===")
    for class_id, v in per_ident.items():
        print("  %-8s scope=%r tv=%s pt=%s grounded=%s support=%s errors=%d" % (
            class_id, v["class_scope_ids"], v["task_version_id"],
            v["published_task_id"], v["grounded_answer_rate"]["value"],
            v["gt_support_rate"]["value"], v["errors"]))
    print("saved:", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
