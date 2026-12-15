"""Launch a disposable, offline three-role product demo on localhost."""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]


def showcase_env(environ):
    env = {key: value for key, value in environ.items()
           if not key.upper().startswith("V2_")}
    env.update(V2_ENV="development", V2_AUTH_MODE="real", TO_OFFLINE_ONLY="1",
               V2_AUTHZ_SEED="1", PYTHONIOENCODING="utf-8")
    return env


def commands(directory, port, with_operations=False):
    db = str(directory / "core.db")
    seed = [sys.executable, str(ROOT / "scripts/seed_learning_demo.py"), "--db", db]
    if with_operations:
        seed.append("--with-operations")
    server = [sys.executable, str(ROOT / "scripts/run_demo.py"),
              "--host", "127.0.0.1", "--port", str(port), "--db", db,
              "--ckpt", str(directory / "ckpt.db"), "--trace", str(directory / "trace.jsonl"),
              "--rag-source", "none"]
    return seed, server


LEARNING_SUITES = ("learner-home", "classroom", "course-assistant", "student-practice",
                   "teacher-workbench", "t35-hint-escalation")
OPERATIONS_SUITES = ("operations-and-access",)


def wait_ready(process, port, timeout=90):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            with opener.open(f"http://127.0.0.1:{port}/readyz", timeout=2) as response:
                if response.status == 200 and json.load(response).get("ok") is True:
                    return process.poll() is None
        except (OSError, URLError, ValueError):
            pass
        time.sleep(0.25)
    return False


def verify_browser(port, with_operations):
    npm = shutil.which("npm")
    if npm is None:
        print("Install Node.js and the Playwright Chrome browser first.", file=sys.stderr)
        return 2
    env = dict(os.environ, TRAININGOPS_BASE_URL=f"http://127.0.0.1:{port}")
    suites = OPERATIONS_SUITES if with_operations else LEARNING_SUITES
    for suite in suites:
        # Playwright clears its output directory at the beginning of each run.
        # Keep each suite's evidence separate, including successful recordings.
        output = ROOT / "web/test-results" / suite
        result = subprocess.run([npm, "--prefix", "web", "run", "test:e2e", "--", suite,
                                 "--output", str(output)], cwd=ROOT, env=env)
        if result.returncode:
            return result.returncode
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--with-operations", action="store_true")
    parser.add_argument("--verify", action="store_true", help="run existing Playwright product scenarios, then stop")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if not (ROOT / "web/dist/index.html").is_file():
        parser.error("build the frontend first: npm --prefix web ci && npm --prefix web run build")
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", args.port))
        except OSError:
            parser.error("port is already in use; choose another --port")
    env = showcase_env(os.environ)
    try:
        with tempfile.TemporaryDirectory(prefix="trainingops-showcase-") as directory:
            seed, server = commands(Path(directory), args.port, args.with_operations)
            result = subprocess.run(seed, cwd=ROOT, env=env)
            if result.returncode:
                return result.returncode
            process = subprocess.Popen(server, cwd=ROOT, env=env)
            try:
                if not wait_ready(process, args.port):
                    print("Demo readiness check failed.", file=sys.stderr)
                    return 1
                print(f"Open http://127.0.0.1:{args.port}/app/learn (or /app/teach, /app/manage).", flush=True)
                print("Synthetic local demo. Ctrl+C stops the server and removes temporary data.", flush=True)
                if args.verify:
                    return verify_browser(args.port, args.with_operations)
                return process.wait()
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
