"""D6 复核：/api/rag/* 到底走哪条路径、闸门是否生效。

结论要点：
  /api/rag/search 与 /api/rag/answer 走 CourseRAGService（合成语料，extended.py:129-167），
  而 B 的 D6 闸门加在 RealLibraryRAGService（真实库路径）。
  因此需要分别验证：
    (a) 合成路径 /api/rag/search|answer   -> 闸门是否覆盖
    (b) 真实库路径 RealLibraryRAGService  -> 闸门是否生效（直接构造服务验证）
    (c) 工具层 search_lesson_materials    -> 同源语义
"""
from __future__ import annotations
import json, os, shutil, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.authz import resolve_material_scope
from src.contracts import ContractError, TrustedContext
from src.persistence import make_engine, make_session_factory, init_db, seed_synthetic_p01
from src.persistence.seed import SYN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")


def try_call(fn, *a, **kw):
    try:
        return {"ok": True, "value": fn(*a, **kw)}
    except ContractError as e:
        return {"ok": False, "fail_code": e.fail_code.value, "message": e.message}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "fail_code": "UNEXPECTED", "message": type(e).__name__ + ": " + str(e)}


def main():
    os.makedirs(EVID, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="d6recheck-")
    lib_copy = os.path.join(tmp, "lib.db")
    shutil.copy2(LIB, lib_copy)
    core = os.path.join(tmp, "core.db")
    eng = make_engine("sqlite:///" + core.replace("\\", "/"))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    out = {"note": "真实库副本；C2 在 published_tasks 中无行（生产现状）"}
    try:
        ctx_c1 = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"], ["C1-SYN"], "T", "R")
        ctx_c2 = TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"], ["C2-SYN"], "T", "R")

        # (a) 合成路径：CourseRAGService
        from src.rag import CourseRAGService, build_syn_index
        syn = {}
        for who, ctx in (("C1", ctx_c1), ("C2", ctx_c2)):
            svc = CourseRAGService(build_syn_index(), ctx)
            for tv in ("TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-NOT-EXIST"):
                r = try_call(svc.search, "轨迹规划", tv, 3)
                if r["ok"]:
                    res = r["value"]
                    syn["%s|%s" % (who, tv)] = {
                        "resolved": res.resolved,
                        "n_citations": len(res.citations),
                        "chunk_ids": [c.chunk_id for c in res.citations],
                    }
                else:
                    syn["%s|%s" % (who, tv)] = r
        out["a_synthetic_CourseRAGService"] = syn

        # (b) 真实库路径：RealLibraryRAGService（B 的闸门在这里）
        from src.rag.library_service import RealLibraryRAGService
        real = {}
        for who, ctx in (("C1", ctx_c1), ("C2", ctx_c2)):
            with sf() as s:
                scope = resolve_material_scope(s, ctx)
            for tv in ("TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-NOT-EXIST"):
                svc = RealLibraryRAGService(ctx, db_path=lib_copy, material_scope=scope)
                r = try_call(svc.search, "示教器", tv, 3)
                if r["ok"]:
                    v = r["value"]
                    real["%s|%s" % (who, tv)] = {
                        "ok": True,
                        "resolved": v.get("resolved"),
                        "n_citations": len(v.get("citations") or v.get("chunks") or []),
                        "publish_check": svc.last_publish_check,
                    }
                else:
                    real["%s|%s" % (who, tv)] = r
        out["b_real_library_RealLibraryRAGService"] = real

        # (c) 工具层：search_lesson_materials（查 published_tasks）
        from src.persistence import TrainingRepository
        repo = TrainingRepository(sf)
        tool = {}
        for who, ctx in (("C1", ctx_c1), ("C2", ctx_c2)):
            for tv in ("TV-SYN-001", "TV-SYN-OTHER-CLASS", "TV-NOT-EXIST"):
                r = try_call(repo.search_lesson_materials, ctx, tv, "轨迹规划", 3)
                tool["%s|%s" % (who, tv)] = (
                    {"ok": True, "n": len(r["value"].evidences)} if r["ok"] else r)
        out["c_tool_search_lesson_materials"] = tool

        # 汇总：三路径对「未发布」的判定是否同源
        key = "C2|TV-SYN-OTHER-CLASS"
        out["verdict"] = {
            "same_task_version": key,
            "synthetic_path": syn.get(key),
            "real_library_path": real.get(key),
            "tool_path": tool.get(key),
            "synthetic_agrees_with_tool": (
                bool(syn.get(key, {}).get("ok") is False) or
                syn.get(key, {}).get("resolved") is False
            ) and bool(tool.get(key, {}).get("ok") is False),
            "real_library_agrees_with_tool": bool(
                (real.get(key) or {}).get("ok") is False),
        }
        with open(os.path.join(EVID, "d6-path-parity.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
