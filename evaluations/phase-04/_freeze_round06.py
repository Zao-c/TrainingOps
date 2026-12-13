# -*- coding: utf-8 -*-
"""phase-04 盲测集冻结：补 frozen/frozen_at/split + sha256 元数据（一次性真实执行）。"""
import hashlib, json, os
from collections import Counter
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BLIND = os.path.join(ROOT, "evaluations", "phase-04", "rag_round06_blind.jsonl")
META = os.path.join(ROOT, "evaluations", "phase-04", "rag_round06_blind.frozen.json")

# 固定冻结时间（可核对、幂等）：Asia/Shanghai
FROZEN_AT = "2026-11-10T13:20:00+08:00"

with open(BLIND, "r", encoding="utf-8") as fh:
    samples = [json.loads(l) for l in fh if l.strip()]

assert len(samples) == 30, "expected 30 samples, got %d" % len(samples)
ids = [s["id"] for s in samples]
assert len(set(ids)) == len(ids), "duplicate ids"
courses = Counter(s["course_code"] for s in samples)
rel = Counter(s["relevance"] for s in samples)

for s in samples:
    # 只追加，不改任何已有字段（尤其 query / expected_evidence / verified_*）
    s["frozen"] = True
    s["frozen_at"] = FROZEN_AT
    # 本轮协议：blind = 盲测，开发/调参阶段一律不可见；final 由最终评测唯一一次使用。
    # 全部 30 条均为 blind；写 eval_round06.py 时按 purpose=final_evaluation 才放行。
    s["split"] = "blind"

with open(BLIND, "w", encoding="utf-8", newline="\n") as fh:
    for s in samples:
        fh.write(json.dumps(s, ensure_ascii=False, sort_keys=False) + "\n")

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()

golden_sha = sha256_file(BLIND)
per_sample_sha = {s["id"]: hashlib.sha256(
    json.dumps(s, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    for s in samples}

meta = {
    "frozen": True,
    "frozen_at": FROZEN_AT,
    "schema_version": "rag-eval-frozen/1",
    "golden_sha256": golden_sha,
    "golden_file": "evaluations/phase-04/rag_round06_blind.jsonl",
    "n_samples": len(samples),
    "n_blind": sum(1 for s in samples if s["split"] == "blind"),
    "n_final": sum(1 for s in samples if s["split"] == "final"),
    "splits": {"blind": sum(1 for s in samples if s["split"] == "blind"),
               "final": sum(1 for s in samples if s["split"] == "final")},
    "relevance": dict(rel),
    "courses": dict(courses),
    "per_sample_sha256": per_sample_sha,
    "frozen_by": "teammate-c (task-16 independent reviewer)",
    "protocol": {
        "blind_visible_to_optimizer": False,
        "final_visible_to_optimizer": False,
        "final_eval_only": True,
        "purpose_required": "final_evaluation",
        "no_hardcoding": "禁止把题面/答案/expected_evidence 的 doc_id 或 chunk_id 写进实现或查询规则",
        "note": "phase-04 盲测集；与 phase-02 的 24 条 / phase-03 的 60 条题面 0 重叠。"
                "开发阶段 A/B 调参不得使用；最终评测只跑一次，首次时间与 sha256 写入 .frozen_state.json。",
    },
}
with open(META, "w", encoding="utf-8") as fh:
    json.dump(meta, fh, ensure_ascii=False, indent=1)

print("BLIND_FILE=" + BLIND)
print("N_SAMPLES=%d" % len(samples))
print("RELEVANCE=" + json.dumps(dict(rel), ensure_ascii=False, sort_keys=True))
print("COURSES=" + json.dumps(dict(courses), ensure_ascii=False, sort_keys=True))
print("SPLITS=" + json.dumps(meta["splits"], ensure_ascii=False, sort_keys=True))
print("GOLDEN_SHA256=" + golden_sha)
print("FROZEN_AT=" + FROZEN_AT)
print("META=" + META)
print("FIRST_LINE=" + json.dumps(samples[0], ensure_ascii=False)[:300])
