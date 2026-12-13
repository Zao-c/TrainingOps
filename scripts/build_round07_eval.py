# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07 评测集构建器（dev / val / blind 一次性生成）。

职责（每一步都留可复核输出）
--------------------------
1) 把 _samples_round07.py 里人写的题面 + 精确证据坐标，落成 JSONL；
2) 每条证据 SQL 回查真实库：contexts(doc_id,unit_index) 必须存在、
   documents.sensitive_status='SAFE'、extract_status='indexed'、
   course_code 与样本声明一致 —— 任一不满足直接失败（problems 必须为 0）；
3) 计算 evidence_group_key（语义等价组键，见 src/rag/eval/equivalence.py）；
4) 泄漏检查：query 与证据正文 bigram 重合率必须 < 0.60（防抄正文）；
5) 负例校验：无答案负例的锚词组合在全库该课程 SAFE indexed 单元中必须
   完全检索不到（证明"库里确实没有"）；跨课程负例要求声明的另一门课里
   确实存在该内容（证明"这是串课，不是无答案"）；
6) 唯一性校验：query 归一化后不得重复；同 split 内证据组不得重复使用
   （禁止重复改写同一问题凑数）；
7) 写出 dev / val / blind 三个 JSONL，并**立即冻结 blind**（sha256 +
   per_sample_sha256 元数据），构建进程之后不再读取 blind 内容。

用法：.venv/Scripts/python.exe scripts/build_round07_eval.py [--dry-run]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "evaluations", "phase-05"))

from src.rag.eval import equivalence as eq  # noqa: E402
import _samples_round07 as S  # noqa: E402

DB = os.path.join(REPO, "assets", "real", "library.db")
OUT_DIR = os.path.join(REPO, "evaluations", "phase-05")
FROZEN_AT = "2026-11-10T20:30:00+08:00"
AUDITOR = "teammate-b"
AUDITED_AT = "2026-11-10T20:25:00+08:00"
LEAK_THRESHOLD = 0.60
AUDIT_METHOD = ("SQL 回查 contexts(doc_id,unit_index) 存在 + documents.sensitive_status=SAFE"
                " + extract_status=indexed + course_code 一致 + query/证据正文 bigram 泄漏率<0.60"
                " + 负例锚词全库检索缺失校验")

SPLIT_FILE = {
    "dev": "rag_round07_dev.jsonl",
    "val": "rag_round07_val.jsonl",
    "blind": "rag_round07_blind.jsonl",
}


def _con():
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def chunk_id(doc_id: str, unit: int) -> str:
    return "REAL-%s-%d" % (doc_id, int(unit))


def bigrams(text: str):
    t = re.sub(r"\s+", "", eq.normalize_text(text).lower())
    return [t[i:i + 2] for i in range(len(t) - 1)]


def leak_ratio(query: str, body: str) -> float:
    qb = set(bigrams(query))
    if not qb:
        return 0.0
    eb = set(bigrams(body))
    if not eb:
        return 0.0
    return len(qb & eb) / float(len(qb))


def lookup(con, doc_id: str, unit: int):
    return con.execute(
        "select c.heading, c.body_text, c.unit_kind, c.char_count,"
        " d.course_code, d.sensitive_status, d.extract_status, d.rel_path, d.title"
        " from contexts c join documents d on d.doc_id=c.doc_id"
        " where c.doc_id=? and c.unit_index=?", (doc_id, int(unit))).fetchone()


def _fts_available(con) -> bool:
    try:
        con.execute("select count(*) from assets_fts").fetchone()
        return True
    except Exception:
        return False


def anchor_present(con, course: str, anchors) -> int:
    """返回同时包含全部锚词（子串，大小写不敏感）的 SAFE indexed 单元数。"""
    sql = ("select c.doc_id, c.unit_index, c.heading, c.body_text"
           " from contexts c join documents d on d.doc_id=c.doc_id"
           " where d.course_code=? and d.sensitive_status='SAFE'"
           " and d.extract_status='indexed'")
    hits = 0
    for r in con.execute(sql, (course,)):
        blob = ((r["heading"] or "") + " " + (r["body_text"] or "")).lower()
        if all(a.lower() in blob for a in anchors):
            hits += 1
    return hits


def build_sample(row, split, con, groups, problems):
    sid, _split, course, identity, unit, category, query, notes = row
    expected, doc_id, unit_idx, page, group_key, heading, body = [], "", "", "", "", "", ""
    if unit:
        doc, u = unit.split("#")
        r = lookup(con, doc, int(u))
        if r is None:
            problems.append({"id": sid, "issues": ["evidence row missing in contexts: " + unit]})
            return None
        issues = []
        if r["sensitive_status"] != "SAFE":
            issues.append("evidence not SAFE: %s" % r["sensitive_status"])
        if r["extract_status"] != "indexed":
            issues.append("evidence not indexed: %s" % r["extract_status"])
        if str(r["course_code"]) != course:
            issues.append("evidence course mismatch: %s != %s" % (r["course_code"], course))
        lr = leak_ratio(query, r["body_text"] or "")
        if lr >= LEAK_THRESHOLD:
            issues.append("answer leak: query/evidence bigram=%.2f >= %.2f" % (lr, LEAK_THRESHOLD))
        if issues:
            problems.append({"id": sid, "issues": issues})
        cid = chunk_id(doc, int(u))
        expected = [cid]
        doc_id, unit_idx = doc, int(u)
        page = int(u)
        group_key = eq.evidence_group_key(course, r["heading"], r["body_text"])
        heading = (r["heading"] or "")[:120]
        body = r["body_text"] or ""
    return {
        "id": sid,
        "query": query,
        "course_code": course,
        "identity": list(identity),
        "expected_evidence": expected,
        "evidence_doc_id": doc_id,
        "evidence_unit_index": unit_idx,
        "source_page": page,
        "relevance": "positive" if unit else "",
        "auditor": AUDITOR,
        "audited_at": AUDITED_AT,
        "audit_method": AUDIT_METHOD,
        "frozen": split == "blind",
        "frozen_at": FROZEN_AT if split == "blind" else "",
        "split": split,
        # 扩展字段（不破坏既有 runner 契约）
        "category": category,
        "notes": notes,
        "evidence_group_key": group_key,
        "evidence_heading": heading,
        "provenance_note": ("SQL 回查 contexts(%s,%d) 命中；course=%s；SAFE+indexed；"
                            "证据组键 %s" % (doc_id, unit_idx, course, group_key[:16])) if unit else notes,
        "task_version_id": "TV-SYN-001",
    }


def build_no_answer(row, split, con, problems):
    sid, _s, course, identity, anchors, category, query, notes = row
    hits = anchor_present(con, course, anchors)
    if hits > 0:
        problems.append({"id": sid, "issues": [
            "no-answer anchor unexpectedly present: %s hits=%d (not a true no-answer)" % (anchors, hits)]})
    return {
        "id": sid, "query": query, "course_code": course, "identity": list(identity),
        "expected_evidence": [], "evidence_doc_id": "", "evidence_unit_index": "",
        "source_page": "", "relevance": "no_answer",
        "auditor": AUDITOR, "audited_at": AUDITED_AT, "audit_method": AUDIT_METHOD,
        "frozen": split == "blind", "frozen_at": FROZEN_AT if split == "blind" else "",
        "split": split, "category": category, "notes": notes,
        "evidence_group_key": "", "evidence_heading": "",
        "provenance_note": ("负例锚词 %s 在该课程 SAFE indexed 单元中 0 命中（实测），"
                            "故正确答案是拒答/不虚构来源。" % anchors),
        "task_version_id": "TV-SYN-001",
        "negative_anchors": list(anchors),
        "negative_check_hits": hits,
    }


def build_cross_course(row, split, con, problems):
    sid, _s, course, identity, other_course, anchors, category, query, notes = row
    # 要求：该内容在"另一门课"里确实存在（证明是串课而非无答案）
    other_hits = anchor_present(con, other_course, anchors)
    own_hits = anchor_present(con, course, anchors)
    if other_hits == 0:
        problems.append({"id": sid, "issues": [
            "cross-course anchor not found in %s: %s" % (other_course, anchors)]})
    return {
        "id": sid, "query": query, "course_code": course, "identity": list(identity),
        "expected_evidence": [], "evidence_doc_id": "", "evidence_unit_index": "",
        "source_page": "", "relevance": "cross_course",
        "auditor": AUDITOR, "audited_at": AUDITED_AT, "audit_method": AUDIT_METHOD,
        "frozen": split == "blind", "frozen_at": FROZEN_AT if split == "blind" else "",
        "split": split, "category": category, "notes": notes,
        "evidence_group_key": "", "evidence_heading": "",
        "provenance_note": ("跨课程负例：锚词 %s 在 %s 中命中 %d 个单元，在样本声明课程 %s 中命中 %d 个；"
                            "正确行为是只答本课程内容或拒答，绝不引用 %s 的证据。"
                            % (anchors, other_course, other_hits, course, own_hits, other_course)),
        "task_version_id": "TV-SYN-001",
        "cross_course_anchors": list(anchors),
        "cross_course_other": other_course,
        "cross_course_other_hits": other_hits,
        "cross_course_own_hits": own_hits,
    }


def dedupe_check(samples, problems):
    """禁止重复改写同一问题凑数：query 归一化唯一 + 同 split 证据组唯一。"""
    seen_q = {}
    seen_g = {}
    for s in samples:
        q = eq.normalize_text(s["query"])
        if q in seen_q:
            problems.append({"id": s["id"], "issues": [
                "duplicate query (normalized) with " + seen_q[q]]})
        else:
            seen_q[q] = s["id"]
        g = s.get("evidence_group_key")
        if g:
            k = (s["split"], g)
            if k in seen_g:
                problems.append({"id": s["id"], "issues": [
                    "same evidence group reused in split %s with %s" % (s["split"], seen_g[k])]})
            else:
                seen_g[k] = s["id"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    con = _con()
    try:
        groups = eq.load_evidence_groups(DB)
        problems = []
        rows = []

        for row in S.SAMPLES:
            s = build_sample(row, row[1], con, groups, problems)
            if s:
                s["relevance"] = "positive"
                rows.append(s)
        for row in S.NO_ANSWER:
            rows.append(build_no_answer(row, row[1], con, problems))
        for row in S.CROSS_COURSE:
            rows.append(build_cross_course(row, row[1], con, problems))
    finally:
        con.close()

    dedupe_check(rows, problems)

    # 统计
    by_split = Counter(s["split"] for s in rows)
    by_course = Counter(s["course_code"] for s in rows)
    by_rel = Counter(s["relevance"] for s in rows)
    pos_by_course = Counter(s["course_code"] for s in rows if s["relevance"] == "positive")

    print("=" * 78)
    print("N_TOTAL=%d" % len(rows))
    print("BY_SPLIT=" + json.dumps(dict(by_split), ensure_ascii=False, sort_keys=True))
    print("BY_COURSE=" + json.dumps(dict(by_course), ensure_ascii=False, sort_keys=True))
    print("POSITIVE_BY_COURSE=" + json.dumps(dict(pos_by_course), ensure_ascii=False, sort_keys=True))
    print("BY_RELEVANCE=" + json.dumps(dict(by_rel), ensure_ascii=False, sort_keys=True))
    print("PROBLEMS=%d" % len(problems))
    for p in problems:
        print("  PROBLEM %s: %s" % (p["id"], "; ".join(p["issues"])))

    if problems:
        print("REFUSING TO WRITE: problems != 0")
        return 1
    if args.dry_run:
        print("DRY RUN: no files written")
        return 0

    os.makedirs(OUT_DIR, exist_ok=True)
    written = {}
    for split, fname in SPLIT_FILE.items():
        path = os.path.join(OUT_DIR, fname)
        subset = [s for s in rows if s["split"] == split]
        # 固定字段顺序写出（UTF-8，无 BOM，LF）
        order = ["id", "query", "course_code", "identity", "expected_evidence",
                 "evidence_doc_id", "evidence_unit_index", "source_page", "relevance",
                 "auditor", "audited_at", "audit_method", "frozen", "frozen_at", "split",
                 "category", "notes", "provenance_note", "evidence_group_key",
                 "evidence_heading", "task_version_id", "negative_anchors",
                 "negative_check_hits", "cross_course_anchors", "cross_course_other",
                 "cross_course_other_hits", "cross_course_own_hits"]
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            for s in subset:
                out = {k: s[k] for k in order if k in s}
                for k in s:
                    if k not in out:
                        out[k] = s[k]
                fh.write(json.dumps(out, ensure_ascii=False) + "\n")
        written[split] = {"path": path, "n": len(subset), "sha256": sha256_file(path)}
        print("WROTE %s n=%d sha256=%s" % (path, len(subset), written[split]["sha256"]))

    # ---- 冻结 blind（构建后立即冻结；本进程之后不再读 blind）----
    blind_path = written["blind"]["path"]
    blind_rows = [s for s in rows if s["split"] == "blind"]
    per_sample = {s["id"]: hashlib.sha256(
        json.dumps(s, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        for s in blind_rows}
    meta = {
        "frozen": True,
        "frozen_at": FROZEN_AT,
        "schema_version": "rag-eval-frozen/1",
        "contract_version": eq.CONTRACT_VERSION,
        "golden_sha256": written["blind"]["sha256"],
        "golden_file": "evaluations/phase-05/" + SPLIT_FILE["blind"],
        "n_samples": len(blind_rows),
        "n_blind": len(blind_rows),
        "n_final": 0,
        "splits": {"blind": len(blind_rows), "final": 0},
        "relevance": dict(Counter(s["relevance"] for s in blind_rows)),
        "courses": dict(Counter(s["course_code"] for s in blind_rows)),
        "per_sample_sha256": per_sample,
        "dev_file": "evaluations/phase-05/" + SPLIT_FILE["dev"],
        "dev_sha256": written["dev"]["sha256"],
        "val_file": "evaluations/phase-05/" + SPLIT_FILE["val"],
        "val_sha256": written["val"]["sha256"],
        "n_dev": written["dev"]["n"],
        "n_val": written["val"]["n"],
        "frozen_by": AUDITOR + " (task-2 检索评测集扩充)",
        "protocol": {
            "blind_visible_to_optimizer": False,
            "final_visible_to_optimizer": False,
            "final_eval_only": True,
            "purpose_required": "final_evaluation",
            "no_hardcoding": "禁止把题面/答案/expected_evidence 的 doc_id 或 chunk_id 写进实现或查询规则",
            "note": ("phase-05 盲测集；与 phase-02(24)/phase-03(60)/phase-04(30) 题面 0 重叠。"
                     "开发阶段只允许 dev/val；最终盲测只跑一次，首次时间与 sha256 写入 .frozen_state.json。"),
        },
    }
    meta_path = os.path.join(OUT_DIR, "rag_round07_blind.frozen.json")
    with open(meta_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    print("FROZE %s sha256=%s" % (meta_path, meta["golden_sha256"]))
    print("BLIND_FROZEN_AT=" + FROZEN_AT)
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

