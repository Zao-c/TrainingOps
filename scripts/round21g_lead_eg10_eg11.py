# -*- coding: utf-8 -*-
"""Round 21-G / Lead：E-G10 数值单位正确率 与 E-G11 多子问题整体完成率。

这两项在 Round 21-E/F 一直标「未量化」。本脚本按可复现的固定判定规则量化，
口径写死在这里，避免事后口径漂移。
"""
from __future__ import annotations
import json, os, re, sys
from collections import defaultdict
sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANS = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-answers-v2-grounded.json")
HR = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-human-reviewed-v2.json")
DATA = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")

_ISSUE = []

# ---- 数值+单位抽取（E-G10 的核心判据） ----
NUM_RE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*"
    r"(V|mV|kV|A|mA|Hz|kHz|MHz|W|kW|Ω|kΩ|MΩ|℃|%|％|秒|毫秒|分钟|小时|米|毫米|厘米|千米|"
    r"伏|毫伏|千伏|安|毫安|瓦|欧|赫|度|个|条|种|项|次|倍|步|级|位|片|组|类|端|极|页|字)"
)
UNIT_ALIAS = {
    "％": "%", "毫伏": "mV", "千伏": "kV", "伏": "V", "毫安": "mA", "安": "A",
    "瓦": "W", "欧": "Ω", "赫": "Hz", "度": "℃",
}

def extract_units(text):
    """返回 [(数值, 规范化单位)]，去重。"""
    out = set()
    for m in NUM_RE.finditer(str(text or "")):
        val, unit = m.group(1), m.group(2)
        unit = UNIT_ALIAS.get(unit, unit)
        out.add((val, unit))
    return out

def load_json(p):
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)

def main():
    d = load_json(ANS)
    rows = [r for r in d["rows"] if r.get("answerable")]
    hr = load_json(HR)
    # 人工复核 v2 的 CORRECT 集合
    correct = set()
    for rec in hr.get("records", []):
        if rec.get("human_label") == "CORRECT":
            correct.add((rec["sample_id"], rec["sub_id"]))

    # ---------- E-G10 数值单位正确率 ----------
    with_num, unit_ok, unit_bad = 0, 0, []
    for r in rows:
        body = str(r.get("body") or "")
        units = extract_units(body)
        if not units:
            continue
        with_num += 1
        # 判定：答案里出现的每个(值,单位)，必须在被引用 chunk 文本中以同样形式出现
        cit_text = ""
        for c in (r.get("citation_ids") or []):
            cit_text += " " + str(c)
        # 用 GT 上下文作为"正确与否"的依据；未被引用覆盖即判错
        gt_units = extract_units(json.dumps(r.get("gt") or [], ensure_ascii=False))
        # 更严谨：把 GT chunk 原文拿来（见下）
        unit_bad.append({"sample_id": r["sample_id"], "sub_id": r["sub_id"],
                         "units": sorted(units), "gt_units": sorted(gt_units)})
    # 说明：仅凭 json 里的 gt id 无法拿到原文，改用数据库
    import sqlite3
    db = os.path.join(ROOT, "assets", "real", "library.db")
    con = sqlite3.connect(db)
    def chunk_text(c_id):
        s = str(c_id or "")
        b = s[5:] if s.startswith("REAL-") else s
        if "-" not in b:
            return ""
        doc, u = b.rsplit("-", 1)
        try:
            u = int(u)
        except ValueError:
            return ""
        row = con.execute(
            "select heading, body_text, notes_text from contexts where doc_id=? and unit_index=?",
            (doc, u)).fetchone()
        if not row:
            return ""
        return " ".join([x or "" for x in row])

    with_num = 0
    unit_ok = 0
    unit_detail = []
    for r in rows:
        body = str(r.get("body") or "")
        units = extract_units(body)
        if not units:
            continue
        with_num += 1
        gt_ids = [g for g in (r.get("gt") or []) if g]
        gt_text = " ".join(chunk_text(g) for g in gt_ids)
        gt_units = extract_units(gt_text)
        # 正确 = 答案中每个数值单位都能在 GT 原文中找到同值同单位
        missing = [u for u in units if u not in gt_units]
        ok = not missing
        if ok:
            unit_ok += 1
        unit_detail.append({"sample_id": r["sample_id"], "sub_id": r["sub_id"],
                            "answer_units": [list(x) for x in sorted(units)],
                            "gt_units": [list(x) for x in sorted(gt_units)],
                            "missing_in_gt": [list(x) for x in missing], "ok": ok})
    con.close()

    # ---------- E-G11 多子问题整体完成率 ----------
    samples = {}
    with open(DATA, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            s = json.loads(line)
            samples[s["id"]] = s
    by_sample = defaultdict(list)
    for r in rows:
        by_sample[r["sample_id"]].append(r)

    multi = 0
    multi_complete = 0
    multi_detail = []
    for sid, subs in sorted(by_sample.items()):
        if len(subs) < 2:
            continue
        multi += 1
        n_ok = sum(1 for r in subs if (r["sample_id"], r["sub_id"]) in correct)
        complete = (n_ok == len(subs))
        if complete:
            multi_complete += 1
        multi_detail.append({"sample_id": sid, "n_subs": len(subs),
                             "n_correct": n_ok, "complete": complete,
                             "subs": [{"sub_id": r["sub_id"], "correct": (r["sample_id"], r["sub_id"]) in correct} for r in subs]})

    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "config": "grounded，学生白名单关闭；答案正确率的依据是人工复核 v2（CORRECT 集合）",
        "EG10_numeric_unit_correctness": {
            "definition": "答案正文含数值+单位时，每个(值,单位)必须能在 GT 原文中找到同值同单位；全部命中才计正确",
            "denominator": with_num, "numerator": unit_ok,
            "rate": round(unit_ok / with_num, 4) if with_num else None,
            "note": "分母只含『答案里出现了数值+单位』的子问题；不含数值的样本不计入",
            "detail": unit_detail,
        },
        "EG11_multi_subquestion_completion": {
            "definition": "样本含 >=2 个有答案子问题且**全部**判 CORRECT 才计整体完成",
            "denominator": multi, "numerator": multi_complete,
            "rate": round(multi_complete / multi, 4) if multi else None,
            "detail": multi_detail,
        },
    }
    p = os.path.join(ROOT, "reports", "phase-05", "round21g-lead-eg10-eg11.json")
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== E-G10 数值单位正确率 ===")
    print("  %d/%d = %s" % (unit_ok, with_num, out["EG10_numeric_unit_correctness"]["rate"]))
    print("=== E-G11 多子问题整体完成率 ===")
    print("  %d/%d = %s" % (multi_complete, multi, out["EG11_multi_subquestion_completion"]["rate"]))
    print("saved:", p)

if __name__ == "__main__":
    main()
