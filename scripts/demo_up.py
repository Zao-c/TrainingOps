# -*- coding: utf-8 -*-
"""阶段 5：一条命令搭起隔离的演示环境。

为什么需要这个脚本
------------------
Docker 不可用时，演示仍然要做完整：生成数据、起服务、健康检查、
跑通预约 → 审批 → 运营看板 → 问数，最后可清理。手工敲五条命令容易漏，
漏了「清理」就会留下一个占端口的进程和一堆临时库。

设计约束
--------
  * **隔离**：所有产物落在 --out 指定的目录，默认 `var/deploy-demo/<时间戳>`；
    不碰仓库里的既有数据。
  * **不猜**：端口被占用就直接失败，不悄悄换端口——换端口后文档里的
    地址就错了。
  * **可清理**：`--clean` 删掉整个演示目录；不强删非本脚本创建的目录。
  * **代理**：启动子进程前清掉 HTTP(S)_PROXY 等变量。本机 `no_proxy` 含
    `[::1]`，httpx 解析会抛 InvalidURL，这是已知环境坑。

用法：
    python scripts/demo_up.py --start            # 生成数据并启动服务
    python scripts/demo_up.py --health           # 只做健康检查
    python scripts/demo_up.py --clean            # 停止并删除演示目录
"""
from __future__ import annotations

import argparse
import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import psutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

#: 演示默认端口。与 README / 文档一致，不做自动漂移。
DEFAULT_PORT = 8765

#: 需要从子进程环境里清掉的代理变量（含小写与 ALL_PROXY）。
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
              "ALL_PROXY", "all_proxy", "NODE_USE_ENV_PROXY")

#: PostgreSQL 目标：演示用 SQLite，必须显式摘掉，避免连到真库。
PG_VARS = ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN",
           "V2_PG_MIG_DSN")
DEMO_METADATA_VERSION = 1


def _paths(out_dir: str) -> dict:
    return {
        "out": out_dir,
        "core": os.path.join(out_dir, "core.db"),
        # 业务库命名固定为 <核心库>-bus.db：服务按这个约定找业务库。
        "biz": os.path.join(out_dir, "core.db-bus.db"),
        "manifest": os.path.join(out_dir, "manifest.json"),
        "ckpt": os.path.join(out_dir, "ckpt.db"),
        "trace": os.path.join(out_dir, "trace.jsonl"),
        "server_log": os.path.join(out_dir, "server.log"),
        "pid": os.path.join(out_dir, "server.pid"),
    }


def _server_args(paths, port):
    return [os.path.join(ROOT, "scripts", "run_demo.py"),
            "--host", "127.0.0.1", "--port", str(port),
            "--db", paths["core"], "--ckpt", paths["ckpt"],
            "--trace", paths["trace"], "--rag-source", "none"]


def demo_env() -> dict:
    """子进程环境：清代理与 PG 目标，认证用 demo 模式。

    认证用 demo 是因为演示要能直接选「教师 / 管理员 / 学生」；
    real 模式需要登录，那属于另一个切片。
    """
    env = dict(os.environ)
    for k in PROXY_VARS:
        env.pop(k, None)
    for k in PG_VARS:
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    env["V2_AUTH_MODE"] = "demo"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) != 0


def http_json(url: str, timeout: float = 5.0):
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except Exception:  # noqa: BLE001
        return -1, {}


def wait_health(base: str, seconds: int = 120) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        st, body = http_json(base + "/api/health", timeout=3)
        if st == 200 and body.get("ok"):
            return True
        time.sleep(0.5)
    return False


def cmd_start(args) -> int:
    """生成数据并启动服务；成功时打印可直接复制的最小演示路线。"""
    out_dir = os.path.realpath(args.out or os.path.join(
        ROOT, "var", "deploy-demo",
        time.strftime("%Y%m%d-%H%M%S")))
    paths = _paths(out_dir)

    if not port_free(args.port):
        print("ERROR: port %d is already in use; refusing to drift to another " 
              "port because the documented URL would then be wrong"
              % args.port, flush=True)
        return 2

    # **拒绝任何已存在的目录**，无论里面有什么。
    # 允许复用目录意味着：旧的服务日志、旧的 pid、甚至别人的文件会被
    # 新一次启动混进来，而 --clean 之后会连它们一起删掉。
    # 演示目录本就该是一次性的，宁可要求换一个路径。
    if os.path.exists(out_dir):
        print("ERROR: %s already exists; refusing to start a demo in an "
              "existing directory (use a new path, or --clean it first if "
              "it is a previous demo)" % out_dir, flush=True)
        return 2

    os.makedirs(out_dir)
    env = demo_env()

    print("[1/3] generating semester data ...", flush=True)
    gen = [sys.executable, os.path.join(ROOT, "scripts",
                                        "generate_semester.py"),
           "--core", paths["core"], "--biz", paths["biz"],
           "--manifest", paths["manifest"], "--source-mode", "semester"]
    r = subprocess.run(gen, cwd=ROOT, env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("ERROR: data generation failed (rc=%d)" % r.returncode,
              flush=True)
        print((r.stderr or "")[-800:], flush=True)
        return 3

    print("[2/3] starting run_demo.py on port %d ..." % args.port,
          flush=True)
    log = open(paths["server_log"], "w", encoding="utf-8")
    cmd = [sys.executable, *_server_args(paths, args.port)]
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log,
                            stderr=subprocess.STDOUT)
    try:
        started_at = psutil.Process(proc.pid).create_time()
    except psutil.Error as exc:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=15)
        log.close()
        print("ERROR: cannot record demo process identity: %s" % exc, flush=True)
        return 4
    with open(paths["pid"], "w", encoding="utf-8") as fh:
        fh.write(str(proc.pid))

    base = "http://127.0.0.1:%d" % args.port
    print("[3/3] waiting for /api/health ...", flush=True)
    if not wait_health(base):
        # 启动失败要停掉子进程，否则会留下占端口的孤儿进程。
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            proc.kill()
        log.close()
        print("ERROR: service did not become healthy; see "
              + paths["server_log"], flush=True)
        return 4

    st, health = http_json(base + "/api/health")
    summary = {
        "version": DEMO_METADATA_VERSION,
        "out_dir": out_dir,
        "base_url": base,
        "port": args.port,
        "pid": proc.pid,
        "started_at": started_at,
        "database": paths["core"],
        "business_database": paths["biz"],
        "router_mode": health.get("router_mode"),
        "auth_mode": (health.get("auth") or {}).get("mode"),
    }
    with open(os.path.join(out_dir, "demo.json"), "w",
              encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    log.close()
    print("READY " + base, flush=True)
    print("  demo data  : " + out_dir, flush=True)
    print("  health     : " + base + "/api/health", flush=True)
    print("  teacher    : " + base + "/teacher", flush=True)
    print("  ops board  : " + base + "/ops", flush=True)
    print("  cleanup    : python scripts/demo_up.py --clean --out "
          + out_dir, flush=True)
    return 0


def cmd_health(args) -> int:
    """只做健康检查；退出码非 0 表示服务不可用。"""
    base = "http://127.0.0.1:%d" % args.port
    st, body = http_json(base + "/api/health")
    if st != 200:
        print("UNHEALTHY status=%s" % st, flush=True)
        return 1
    print("HEALTHY " + json.dumps({
        "router_mode": body.get("router_mode"),
        "auth_mode": (body.get("auth") or {}).get("mode"),
    }, ensure_ascii=False))
    return 0


def _read_metadata(out_dir: str):
    """读并**校验**运行元数据；返回 (meta, error)。

    为什么不能只看 demo.json 是否存在：空文件、坏 JSON、别人的同名文件
    都能满足「标记存在」，但它们并不证明这个目录由我们的启动入口创建。
    删除是不可逆的，所以这里要求字段齐全且取值合理。
    """
    path = os.path.join(out_dir, "demo.json")
    if not os.path.exists(path):
        return None, "demo.json missing; not a demo directory"
    try:
        with open(path, encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, "demo.json unreadable (%s)" % type(exc).__name__
    if not isinstance(meta, dict):
        return None, "demo.json must be an object"
    required = ("version", "out_dir", "pid", "port", "database", "started_at")
    missing = [k for k in required if k not in meta]
    if missing:
        return None, "demo.json missing fields: " + ", ".join(missing)
    try:
        pid, port = meta["pid"], meta["port"]
        started_at = float(meta["started_at"])
    except (TypeError, ValueError, OverflowError):
        return None, "demo.json started_at must be a finite timestamp"
    if type(pid) is not int or type(port) is not int or pid <= 0 or not 1 <= port <= 65535:
        return None, "demo.json pid/port out of range"
    if meta["version"] != DEMO_METADATA_VERSION or not math.isfinite(started_at) or started_at <= 0:
        return None, "demo.json version or process creation timestamp is invalid"
    # 目录必须对得上：防止把 A 目录的 demo.json 复制到 B 目录来骗过清理。
    declared = os.path.normcase(os.path.abspath(str(meta["out_dir"])))
    actual = os.path.normcase(os.path.abspath(out_dir))
    if declared != actual:
        return None, ("demo.json belongs to %s, not this directory"
                      % declared)
    paths = _paths(out_dir)
    if meta["database"] != paths["core"]:
        return None, "demo.json database does not match this directory"
    try:
        with open(paths["pid"], encoding="utf-8") as fh:
            if fh.read().strip() != str(pid):
                return None, "server.pid does not match demo.json"
    except OSError:
        return None, "server.pid missing or unreadable"
    return meta, ""


def _pid_belongs_to_demo(pid: int, meta) -> bool:
    try:
        proc = psutil.Process(pid)
        return (proc.create_time() == float(meta["started_at"])
                and proc.cmdline()[1:] == _server_args(_paths(meta["out_dir"]), meta["port"]))
    except psutil.Error:
        return False


def _demo_files(path: str):
    paths = _paths(path)
    known = {os.path.basename(item) for key, item in paths.items() if key != "out"}
    known.add("demo.json")
    for key in ("core", "biz", "ckpt"):
        for suffix in ("-wal", "-shm", "-journal"):
            known.add(os.path.basename(paths[key]) + suffix)
    with os.scandir(path) as entries:
        files = []
        for entry in entries:
            if entry.name not in known or not entry.is_file(follow_symlinks=False):
                raise ValueError("unexpected entry: " + entry.name)
            files.append(entry.name)
    return sorted(files, key=lambda name: (name == "demo.json", name == "server.pid"))


def cmd_clean(args) -> int:
    """停止子进程并删除演示目录，前提是能**证明**它是我们建的。

    判定顺序（任一不满足即拒绝，不停止、不删除）：
      1. demo.json 存在且结构合法（字段齐全、pid/port 合理）；
      2. 元数据里的 out_dir 与目标目录一致；
      3. 若进程仍在，PID 必须确实是本次启动记录的那个进程。

    为什么这么严格：删除不可逆，而 pid 会被复用。空标记、坏标记、
    陈旧 pid 都可能让清理误删别人的目录或误杀无关进程。
    """
    if not args.out:
        print("ERROR: --clean needs --out <demo dir>", flush=True)
        return 2

    out_dir = os.path.abspath(args.out)
    if os.path.normcase(os.path.realpath(out_dir)) != os.path.normcase(out_dir):
        print("ERROR: use the actual demo directory path", flush=True)
        return 2
    meta, err = _read_metadata(out_dir)
    if err:
        print("ERROR: %s; refusing to stop or delete anything in %s"
              % (err, out_dir), flush=True)
        return 2

    try:
        _demo_files(out_dir)
    except (ValueError, OSError) as exc:
        print("ERROR: cleanup refused: %s" % exc, flush=True)
        return 2
    pid = meta["pid"]
    if process_alive(pid):
        if not _pid_belongs_to_demo(pid, meta):
            print("ERROR: pid %d is running but does not match this demo's "
                  "start record; refusing to stop it or delete %s"
                  % (pid, out_dir), flush=True)
            return 5
        if not stop_process(pid, meta):
            print("ERROR: pid %d is still running; refusing to delete %s "
                  "while it holds its files. Stop it, then re-run --clean."
                  % (pid, out_dir), flush=True)
            return 4

    if not remove_tree(out_dir):
        print("ERROR: cleanup incomplete: %s" % out_dir, flush=True)
        return 3
    print("removed " + out_dir, flush=True)
    return 0


def process_alive(pid: int) -> bool:
    return psutil.pid_exists(pid)


def stop_process(pid: int, meta, timeout: float = 10.0) -> bool:
    try:
        proc = psutil.Process(pid)
        if (proc.create_time() != float(meta["started_at"])
                or proc.cmdline()[1:] != _server_args(_paths(meta["out_dir"]), meta["port"])):
            return False
        proc.terminate()
        proc.wait(timeout=timeout)
        return True
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False


def remove_tree(path: str) -> bool:
    """Remove only known regular demo files and then the empty directory."""
    deadline = time.monotonic() + 3
    while True:
        try:
            for name in _demo_files(path):
                os.unlink(os.path.join(path, name))
            os.rmdir(path)
            return True
        except FileNotFoundError:
            return not os.path.exists(path)
        except PermissionError as exc:
            # Windows can keep inherited SQLite and log handles briefly after exit.
            if time.monotonic() >= deadline:
                print(f"ERROR: {exc}", flush=True)
                return False
            time.sleep(0.1)
        except (OSError, ValueError) as exc:
            print(f"ERROR: {exc}", flush=True)
            return False


def main() -> int:
    ap = argparse.ArgumentParser(description="隔离演示环境（一条命令）")
    ap.add_argument("--start", action="store_true",
                    help="生成数据并启动服务")
    ap.add_argument("--health", action="store_true", help="只做健康检查")
    ap.add_argument("--clean", action="store_true", help="停止并删除演示目录")
    ap.add_argument("--out", default="",
                    help="演示目录（默认 var/deploy-demo/<时间戳>）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    a = ap.parse_args()

    if a.clean:
        return cmd_clean(a)
    if a.health:
        return cmd_health(a)
    if a.start:
        return cmd_start(a)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
