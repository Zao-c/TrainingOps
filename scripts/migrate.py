"""CLI for versioned schema migrations (Round 10 / A2).

    .venv/Scripts/python.exe scripts/migrate.py status
    .venv/Scripts/python.exe scripts/migrate.py upgrade --kind core
    .venv/Scripts/python.exe scripts/migrate.py stamp   --kind business
    .venv/Scripts/python.exe scripts/migrate.py history --kind core
    .venv/Scripts/python.exe scripts/migrate.py repair  --kind business

Exit code 0 = the action really succeeded; any exception exits 1 with the
traceback intact (a migration that half-applied must never look like success).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.persistence import migrate as MIG  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["status", "upgrade", "downgrade", "stamp", "history", "repair"])
    ap.add_argument("--kind", default="", help="core | business (default: both for status)")
    ap.add_argument("--url", default="", help="explicit DSN; default resolution is target.py")
    ap.add_argument("--revision", default="", help="target revision (default head / -1)")
    a = ap.parse_args()

    if a.action == "repair":
        if a.kind != "business" or a.revision:
            ap.error("repair requires --kind business and uses the applied revision")
        print(a.kind, "->", MIG.repair_hold_index(a.kind, a.url or None))
        return 0

    kinds = [a.kind] if a.kind else list(MIG.KINDS)
    url = a.url or None

    if a.action == "status":
        print(json.dumps(MIG.describe(), indent=2, ensure_ascii=False))
        return 0

    for kind in kinds:
        if a.action == "upgrade":
            print(kind, "->", MIG.upgrade(kind, url, a.revision or "head"))
        elif a.action == "downgrade":
            print(kind, "->", MIG.downgrade(kind, url, a.revision or "-1"))
        elif a.action == "stamp":
            print(kind, "->", MIG.stamp_baseline(kind, url))
        elif a.action == "history":
            for row in MIG.history(kind, url):
                print(kind, row["revision"], row["down_revision"] or "-", row["doc"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
