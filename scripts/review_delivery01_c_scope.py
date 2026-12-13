"""Agent C · D6/D7 · 授权范围与共享课件/跨班泄漏的直接验证（不经过 HTTP 参数误用）。

直接调用 resolve_material_scope()（真实实现），并用真实库副本做检索，
确认：
  1. C1 / C2 各自的 MaterialScope 真实内容
  2. 共享课件 doc_df530d4ea4f229c3 是否真的在两班的 scope 里且可命中
  3. 双向跨班：C1 能否看到 C2 的单文档授权 doc_4c9041c572140bdc，反之亦然
  4. 他班训练记录：C2 能否读 TR-SYN-A / C1 能否读 TR-SYN-B
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.authz import resolve_material_scope
from src.contracts import ContractError, TrustedContext
from src.persistence import make_engine, make_session_factory, init_db, seed_synthetic_p01
from src.persistence.seed import (SYN, SAMPLE_GRANTED_DOC_ID,
                                  SAMPLE_SHARED_DOC_ID, GHOST_SHARED_DOC_ID)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB_PROD = os.path.join(ROOT, "assets", "real", "library.db")


def scope_to_dict(s):
    return {
        "class_ids": list(s.class_ids),
        "course_codes": list(s.course_codes),
        "doc_ids": list(s.doc_ids),
        "shared_doc_ids": list(s.shared_doc_ids),
        "granted_doc_ids": list(s.granted_doc_ids),
        "empty": s.empty,
        "contract_version": s.contract_version,
    }


def main():
    os.makedirs(EVID, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="scope-")
    lib_copy = os.path.join(tmpdir, "lib.db")
    out = {}
    try:
        shutil.copy2(LIB_PROD, lib_copy)
        core = os.path.join(tmpdir, "core.db")
        eng = make_engine("sqlite:///" + core.replace("\\", "/"))
        init_db(eng, seed_synthetic_p01)
        sf = make_session_factory(eng)

        ctx_a = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                            [SYN["class_1"]], "T", "R")
        ctx_b = TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                            [SYN["class_2"]], "T", "R")
        ctx_t = TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                            [SYN["class_1"]], "T", "R")

        with sf() as s:
            out["C1_scope"] = scope_to_dict(resolve_material_scope(s, ctx_a))
        with sf() as s:
            out["C2_scope"] = scope_to_dict(resolve_material_scope(s, ctx_b))
        with sf() as s:
            out["T1_scope"] = scope_to_dict(resolve_material_scope(s, ctx_t))
        # 空 class_scope -> 必须 empty
        ctx_none = TrustedContext.from_session("U-X", "student", SYN["tenant"], [], "T", "R")
        with sf() as s:
            out["EMPTY_scope"] = scope_to_dict(resolve_material_scope(s, ctx_none))
        # 未知班级 -> 必须 empty
        ctx_unknown = TrustedContext.from_session("U-Y", "student", SYN["tenant"],
                                                  ["C9-UNKNOWN"], "T", "R")
        with sf() as s:
            out["UNKNOWN_scope"] = scope_to_dict(resolve_material_scope(s, ctx_unknown))

        # 共享课件是否在两班 scope 内
        shared = SAMPLE_SHARED_DOC_ID
        out["shared_doc_checks"] = {
            "doc_id": shared,
            "ghost_doc_id": GHOST_SHARED_DOC_ID,
            "granted_doc_id_C2": SAMPLE_GRANTED_DOC_ID,
            "C1_has_shared": shared in out["C1_scope"]["shared_doc_ids"],
            "C2_has_shared": shared in out["C2_scope"]["shared_doc_ids"],
            "C1_has_C2_granted_doc": SAMPLE_GRANTED_DOC_ID in out["C1_scope"]["granted_doc_ids"],
            "C2_has_C2_granted_doc": SAMPLE_GRANTED_DOC_ID in out["C2_scope"]["granted_doc_ids"],
            "C1_has_ghost": GHOST_SHARED_DOC_ID in out["C1_scope"]["shared_doc_ids"],
            "C2_has_ghost": GHOST_SHARED_DOC_ID in out["C2_scope"]["shared_doc_ids"],
        }

        # 真实库：共享课件是否可被检索到（scope=library 的实际检索实现）
        from src.library.db import connect
        from src.library.search import Library
        lib = Library(lib_copy)
        try:
            out["shared_doc_retrievable"] = {}
            for who, scope in (("C1", out["C1_scope"]), ("C2", out["C2_scope"])):
                from src.authz.scope import MaterialScope
                ms = MaterialScope(class_ids=tuple(scope["class_ids"]),
                                   course_codes=tuple(scope["course_codes"]),
                                   doc_ids=tuple(scope["doc_ids"]),
                                   shared_doc_ids=tuple(scope["shared_doc_ids"]))
                try:
                    hits = lib.search_contexts("电子技术", limit=10, safe_only=True,
                                               material_scope=ms)
                    ids = sorted({h.doc_id for h in hits})
                    out["shared_doc_retrievable"][who] = {
                        "n_hits": len(hits), "doc_ids": ids,
                        "shared_hit": shared in ids,
                    }
                except Exception as exc:  # noqa: BLE001
                    out["shared_doc_retrievable"][who] = {
                        "error": type(exc).__name__ + ": " + str(exc)}
        finally:
            try:
                lib.close()
            except Exception:
                pass

        # 他班训练记录：C2 读 TR-SYN-A，C1 读 TR-SYN-B
        from src.persistence import TrainingRepository
        repo = TrainingRepository(sf)
        out["cross_run_reads"] = {}
        for who, ctx, run in (("C2_reads_TR-A", ctx_b, SYN["run_a"]),
                              ("C1_reads_TR-B", ctx_a, SYN["run_b"]),
                              ("C1_reads_TR-A", ctx_a, SYN["run_a"]),
                              ("C2_reads_TR-B", ctx_b, SYN["run_b"])):
            try:
                o = repo.get_training_progress(ctx, run)
                out["cross_run_reads"][who] = {"ok": True,
                                               "run": o.training_run_id}
            except ContractError as exc:
                out["cross_run_reads"][who] = {"ok": False,
                                               "fail_code": exc.fail_code.value}
        # 教师跨班
        try:
            o = repo.get_training_progress(ctx_t, SYN["run_b"])
            out["cross_run_reads"]["T1_reads_TR-B"] = {"ok": True}
        except ContractError as exc:
            out["cross_run_reads"]["T1_reads_TR-B"] = {"ok": False,
                                                       "fail_code": exc.fail_code.value}

        with open(os.path.join(EVID, "scope-and-leak.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
