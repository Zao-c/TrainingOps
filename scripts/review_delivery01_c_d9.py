"""Agent C · D9 取证：空 task_version_id 的隐式默认值。

Lead 裁决：单列 D9（隐式默认值 = 未声明课次却按某课次处理），给优先级。

核查点：
  1. 源码里所有 "or 'TV-SYN-001'" 之类的隐式回落
  2. 空 task_version_id 时的实际行为（HTTP 实测）
  3. 与"未声明课次"应有的语义（course_knowledge）是否一致
"""
from __future__ import annotations
import json, os, re, shutil, sys, tempfile, threading, urllib.error, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.persistence import make_engine, init_db, seed_synthetic_p01

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
LIB = os.path.join(ROOT, "assets", "real", "library.db")


def call(base, path, token):
    req = urllib.request.Request(base + path, headers={"X-Session-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return {"status": r.status, "body": json.loads(r.read().decode())}
    except urllib.error.HTTPError as e:
        try: b = json.loads(e.read().decode())
        except Exception: b = {}
        return {"status": e.code, "body": b}
    except Exception as e:
        return {"status": None, "error": str(e)}


def main():
    os.makedirs(EVID, exist_ok=True)
    out = {}
    # 1) 源码扫描：隐式回落点
    hits = []
    pat = re.compile(r'or\s+"TV-SYN-001"|or\s+\'TV-SYN-001\'|or\s+SYN\["task_version"\]'
                     r'|get\("task_version_id"\)\s*or')
    for base_dir in ("src/api", "src/rag", "src/agent"):
        for fn in sorted(os.listdir(os.path.join(ROOT, base_dir))):
            if not fn.endswith(".py"):
                continue
            p = os.path.join(ROOT, base_dir, fn)
            with open(p, encoding="utf-8") as fh:
                for i, line in enumerate(fh, 1):
                    if pat.search(line):
                        hits.append({"file": "%s/%s" % (base_dir, fn), "line": i,
                                     "code": line.strip()[:150]})
    out["source_implicit_defaults"] = hits

    # 2) HTTP 实测：空 / 缺省 task_version_id
    tmp = tempfile.mkdtemp(prefix="d9-")
    lib = os.path.join(tmp, "lib.db")
    shutil.copy2(LIB, lib)
    os.environ["V2_LIBRARY_DB"] = lib
    core = os.path.join(tmp, "core.db")
    init_db(make_engine("sqlite:///" + core.replace("\\", "/")), seed_synthetic_p01)
    app = V2Application(core, os.path.join(tmp, "c.db"), os.path.join(tmp, "t.jsonl"),
                        rag_source="library")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    try:
        probes = {}
        q = urllib.parse.quote("轨迹规划")
        for who, tok in (("C1", "demo-student-a"), ("C2", "demo-student-b")):
            for label, url in (
                ("no_param", "/api/rag/search?q=%s" % q),
                ("empty_param", "/api/rag/search?q=%s&task_version_id=" % q),
                ("blank_param", "/api/rag/search?q=%s&task_version_id=%%20%%20" % q),
            ):
                r = call(base, url, tok)
                b = r.get("body") or {}
                res = b.get("result") or {}
                probes["%s|%s" % (who, label)] = {
                    "http": r["status"],
                    "resolved": res.get("resolved"),
                    "echoed_task_version_id": res.get("task_version_id"),
                    "n_citations": len(res.get("citations") or []),
                    "fail_code": b.get("fail_code"),
                }
            # generate/pack 同样有回落
            r = call(base, "/api/generate/pack", tok)
            b = r.get("body") or {}
            probes["%s|generate_pack_no_param" % who] = {
                "http": r["status"], "fail_code": b.get("fail_code"),
                "echoed": ((b.get("result") or {}).get("task_version_id")),
            }
        out["http_probes"] = probes

        # 3) 语义对照：classify_question_scope 对空串的判定
        from src.rag.service import classify_question_scope
        out["classify_question_scope"] = {
            "None": classify_question_scope(None),
            "empty_str": classify_question_scope(""),
            "blank": classify_question_scope("   "),
            "valid": classify_question_scope("TV-SYN-001"),
            "note": "course_knowledge = 不查 published_tasks；lesson_bound = 必须查",
        }
    finally:
        srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)

    with open(os.path.join(EVID, "d9-implicit-default.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    print(json.dumps(out, ensure_ascii=False, indent=2)[:6000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
