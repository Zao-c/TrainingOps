"""Launch a disposable, offline three-role product demo on localhost."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def showcase_env(environ):
    env = {key: value for key, value in environ.items()
           if not key.upper().startswith("V2_")}
    env.update(V2_ENV="development", V2_AUTH_MODE="real", TO_OFFLINE_ONLY="1",
               V2_AUTHZ_SEED="0", PYTHONIOENCODING="utf-8")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--with-operations", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if not (ROOT / "web/dist/index.html").is_file():
        parser.error("build the frontend first: npm --prefix web ci && npm --prefix web run build")
    env = showcase_env(os.environ)
    try:
        with tempfile.TemporaryDirectory(prefix="trainingops-showcase-") as directory:
            seed, server = commands(Path(directory), args.port, args.with_operations)
            result = subprocess.run(seed, cwd=ROOT, env=env)
            if result.returncode:
                return result.returncode
            print(f"Open http://127.0.0.1:{args.port}/app/learn (or /app/teach, /app/manage).", flush=True)
            print("Synthetic local demo. Ctrl+C stops the server and removes temporary data.", flush=True)
            return subprocess.run(server, cwd=ROOT, env=env).returncode
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
