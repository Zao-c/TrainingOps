"""Start the V2 local demo server (REAL runnable).

Two clearly separated modes (m04212 任务一):

  LOCAL SUBSTITUTE (default, no key needed)
    .venv/Scripts/python.exe scripts/run_demo.py --port 8765

  REAL MODEL (explicit configuration required)
    .venv/Scripts/python.exe scripts/run_demo.py --port 8765 \
        --credential-file <local file with experimental_bearer_token> --model deepseek-flash

The credential file is read by the BACKEND ONLY. It never enters the page HTML,
never appears in an HTTP response, and must never be committed. /api/health only
exposes a sha256[:8] fingerprint.

Ctrl-C to stop. SQLite / SqliteSaver remain LOCAL SUBSTITUTES in both modes.
"""
import argparse
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.api.app import V2Application, make_server
from src.agent.model_router import DEFAULT_MODEL, make_real_router


def demo_router_factory(credential_file, *, model=DEFAULT_MODEL, base_url=None, course_answers=False):
    if not credential_file:
        return None

    def create_router():
        return make_real_router(credential_file, base_url=base_url, model=model,
                                course_answers=course_answers)

    return create_router


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--transport", choices=("legacy", "asgi"), default="legacy",
                    help="HTTP adapter: legacy demo (default) or FastAPI/Uvicorn")
    ap.add_argument("--db", default="")
    ap.add_argument("--ckpt", default="")
    ap.add_argument("--trace", default="")
    ap.add_argument("--credential-file", default="",
                    help="local credential file (backend-only). Enables the REAL model.")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--base-url", default="")
    ap.add_argument("--real-course-answers", action="store_true",
                    help="send verified chapter excerpts to the configured answer model")
    ap.add_argument("--use-rag", action="store_true", default=None,
                    help="EXPLICIT legacy synthetic CH-SYN-* RAG (rollback mode)")
    ap.add_argument("--rag-source", default="", choices=["", "library", "synthetic", "none"],
                    help="library (default) | synthetic | none; overrides V2_RAG_SOURCE/--use-rag")
    a = ap.parse_args()
    if a.transport == "asgi" and not 1 <= a.port <= 65535:
        ap.error("ASGI transport requires an explicit port between 1 and 65535")
    if a.real_course_answers and not a.credential_file:
        ap.error("--real-course-answers requires --credential-file")
    if a.credential_file and not os.path.isfile(a.credential_file):
        ap.error("credential file not found")

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tag = uuid.uuid4().hex[:8]
    db = a.db or os.path.join(root, "reports", "phase-01", "test-evidence", "demo-" + tag + ".db")
    ckpt = a.ckpt or os.path.join(root, "reports", "phase-01", "test-evidence", "demo-" + tag + "-ckpt.db")
    trace = a.trace or os.path.join(root, "reports", "phase-01", "test-evidence", "demo-" + tag + "-trace.jsonl")

    router_factory = demo_router_factory(a.credential_file, base_url=a.base_url or None,
                                         model=a.model, course_answers=a.real_course_answers)
    app = V2Application(db, ckpt, trace, router_factory=router_factory,
                        use_rag=(a.use_rag or None), rag_source=(a.rag_source or None))
    srv = make_server(app, a.host, a.port) if a.transport == "legacy" else None
    base = "http://" + a.host + ":" + str(srv.server_address[1] if srv else a.port)
    h = app.health()
    print("V2 demo listening on " + base + "/", flush=True)
    print("  student page : " + base + "/", flush=True)
    print("  teacher page : " + base + "/teacher", flush=True)
    print("  main page    : " + base + "/main  (9 tabs)", flush=True)
    print("  trace (masked): " + trace, flush=True)
    print("  ROUTER MODE  : " + h["router_mode"], flush=True)
    print("  router       : " + str(h["router"]), flush=True)
    # TO-04 / AI-01：启动横幅同样只从真实装配派生，不写死厂商名。
    # 之前这里固定打印 deepseek-flash，用 gemini 等自定义模型时是**错的**。
    caps = app.capabilities()
    print("  capability   : " + caps["capability"]
          + "  (family=" + str(caps["provider_family"])
          + ", model=" + str(caps["provider_model"]) + ")", flush=True)
    if h["router_mode"] == "real_model":
        d = h.get("router_detail") or {}
        print("  model        : " + str(d.get("model_id")), flush=True)
        print("REAL MODEL MODE: " + str(caps["note"]), flush=True)
        print("If the model call fails, the page shows a DEGRADED badge and the answer"
              " falls back to local rules - it is never reported as AI success.", flush=True)
    else:
        print("LOCAL SUBSTITUTE MODE: deterministic keyword router. Nothing on the page is AI-generated.", flush=True)
    print("RAG: source=" + h["rag_source"]
          + " (default=" + h["rag_default"] + ")"
          + "; library_available=" + str(h["rag_library_available"])
          + "; explicit --use-rag=legacy synthetic, --rag-source=none=EV-SYN-* stub",
          flush=True)
    backends = h["persistence"]
    print("Persistence: " + ", ".join(
        f"{domain}={backends[domain]['backend']}"
        for domain in ("core", "business", "checkpoint")
    ), flush=True)
    if a.transport == "asgi":
        from src.api.asgi import serve_asgi
        serve_asgi(app, host=a.host, port=a.port)
        return 0
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("stopped.", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
