"""小批量视觉标注（默认 dry-run：只打印哪些素材可外发，不发送任何内容）。

真正外发必须显式加 --allow-external，且素材需同时满足：
源文档敏感结论 SAFE + 图片启发式 SAFE + 非 EMF/WMF。
用法：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/vision_batch.py --limit 10 --dry-run
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/vision_batch.py --limit 10 --allow-external
"""
import argparse
import json
import sys

sys.path.insert(0, ".")
from src.library.annotate import plan_vision_batch, run_vision_batch
from src.library.search import Library

CREDENTIAL_FILE = r"C:/Users/Lenovo/.codex/config.toml.bak"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--allow-external", action="store_true",
                    help="允许向外部视觉模型发送通过敏感检查的图片")
    ap.add_argument("--credential", default=CREDENTIAL_FILE)
    args = ap.parse_args()

    lib = Library("assets/real/library.db")
    cands = plan_vision_batch(lib, limit=args.limit)
    print("candidates %d, eligible %d" % (len(cands), sum(c.eligible for c in cands)))
    for c in cands:
        print(("  OK   " if c.eligible else "  SKIP ") + c.asset_id + " | " + c.reason)
    lib.close()

    if not args.allow_external:
        print("dry-run：未发送任何内容。确认上面的素材已通过敏感检查后加 --allow-external。")
        return 0
    rep = run_vision_batch("assets/real/library.db", args.credential,
                           limit=args.limit, allow_external=True)
    print(json.dumps({k: rep[k] for k in ("requested", "sent", "succeeded", "failed")},
                     ensure_ascii=False))
    if rep["errors"]:
        print("errors", json.dumps(rep["errors"], ensure_ascii=False))
    return 0 if rep["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
