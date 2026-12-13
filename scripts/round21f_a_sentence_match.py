
# -*- coding: utf-8 -*-
"""Round 21-F / Agent A v2: term-level evidence support + four-class inconsistency."""
from __future__ import annotations
import json, re, sqlite3, sys, os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "assets", "real", "library.db")
ART = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-answers-v2-grounded.json")

_CITE = re.compile(r"(第\s*\d+\s*页|unit_index\s*=|（PDF 页码|\.pdf|\.docx|\.pptx|依据：|【转换副本】)")
MARK = re.compile(r"^[①②③④⑤⑥⑦⑧⑨⑩\d\.\、\s◼■●・\-—]+")
NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:[a-zA-ZΩμ]+|%|％|V|A|mA|kV|mV|Hz|ms|ns|s|W|Ω|℃|度|伏|安|瓦|欧|赫|秒|分|米|m|mm|cm|页|个|条|种|项|次|倍|步|级|位|只|片|组|类|端|极)")
MODEL = re.compile(r"\b(?:[A-Z]{1,4}\d{2,5}[A-Z]?|\d+[A-Z]{2,}\d*|CD\d{4,5}|74LS\d+|CC\d{4,5}|GTO|IC\d+[a-z]?|T[12]|G极)\b")
UNIT = re.compile(r"(伏|安|瓦|欧|赫|秒|米|度|℃|%|％|V|A|W|Ω|Hz|mA|kV|mV|ms|ns)")
COND = re.compile(r"(当|若|如果|前提|条件|情况下|时|在.*下|需|必须|应)")
HEADINGISH = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9（）()\s、，,。：:·\-—]{0,24}$")
VERB = re.compile(r"(是|为|称为|包括|包含|由|有|应|需|必须|可|能|要|采用|使用|表示|分为|构成|等于|大于|小于|一般|左右|以内|以上|叫作|即|指|属于|对应|落在|处于|导通|截止|显示|检查|测试|测量|排查|查)")

def norm(s):
    return re.sub(r"[\s\u3000]+", "", str(s or ""))

def cjk_bigrams(s):
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s or ""))
    return set(s[i:i+2] for i in range(max(0, len(s)-1)))

def strip_sources(text):
    t = str(text or "")
    for p in ("依据当前课次已授权资料：", "按子问题分别回答：", "根据已授权资料，"):
        t = t.replace(p, "")
    parts = re.split(r"[；\n]", t)
    keep = [p.strip() for p in parts if p.strip() and not _CITE.search(p)]
    return " ".join(keep).strip()

def split_sentences(body):
    out = []
    for p in re.split(r"[。！？；\n]+", body):
        p = MARK.sub("", p.strip())
        if len(norm(p)) >= 4:
            out.append(p)
    return out

def is_heading_only(s):
    """A fragment that is just a section title / list label, no assertion."""
    n = norm(s)
    if len(n) < 6: return True
    if NUM.search(s): return False
    if not VERB.search(s) and len(n) <= 24: return True
    return False

def cov(sentence, chunk):
    gs = cjk_bigrams(sentence)
    if not gs: return 0.0
    gc = cjk_bigrams(chunk)
    if not gc: return 0.0
    return len(gs & gc) / float(len(gs))

def toks(pattern, text):
    return set(m.group(0).strip() for m in pattern.finditer(str(text or "")))

def load_chunks(con, ids):
    out = {}
    for cid in ids:
        if not cid: continue
        b = str(cid)[5:] if str(cid).startswith("REAL-") else str(cid)
        if "-" not in b: continue
        doc, unit = b.rsplit("-", 1)
        try: u = int(unit)
        except ValueError: continue
        r = con.execute("select heading, body_text, notes_text from contexts where doc_id=? and unit_index=?", (doc, u)).fetchone()
        if r:
            out[cid] = {"heading": r[0] or "", "text": ((r[1] or "") + " " + (r[2] or "")).strip()}
    return out

def analyze(row, con, thr=0.35):
    raw = str(row.get("answer") or "")
    body = strip_sources(raw)
    sents = split_sentences(body)
    cits = [c for c in (row.get("citation_ids") or []) if c]
    gts = [g for g in (row.get("gt") or []) if g]
    cmap = load_chunks(con, list(dict.fromkeys(cits + gts)))
    gt_text = " ".join(cmap[g]["text"] + " " + cmap[g]["heading"] for g in gts if g in cmap)
    cit_text = " ".join(cmap[c]["text"] + " " + cmap[c]["heading"] for c in cits if c in cmap)
    gt_head = " ".join(cmap[g]["heading"] for g in gts if g in cmap)

    rows = []
    for s in sents:
        hdr = is_heading_only(s)
        rows.append({
            "sentence": s, "heading_only": hdr,
            "cov_gt": round(cov(s, gt_text), 3),
            "cov_cit": round(cov(s, cit_text), 3),
            "num_gt": toks(NUM, s) <= toks(NUM, gt_text) if toks(NUM, s) else True,
            "model_gt": toks(MODEL, s) <= toks(MODEL, gt_text) if toks(MODEL, s) else True,
        })
    subst = [r for r in rows if not r["heading_only"]]
    sup_gt = [r for r in subst if r["cov_gt"] >= thr and r["num_gt"] and r["model_gt"]]
    return {
        "body": body, "n_sent": len(sents), "n_subst": len(subst),
        "n_sup_gt": len(sup_gt),
        "supported": len(subst) > 0 and len(sup_gt) == len(subst),
        "any_support": len(sup_gt) > 0,
        "gt_in_cits": any(g in cits for g in gts),
        "gt_resolvable": bool(gt_text),
        "sentences": rows,
        "gap_abstain": "资料缺口" in raw or "不作答" in raw,
    }

def main():
    d = json.load(open(ART, encoding="utf-8"))
    rows = [r for r in d["rows"] if r["answerable"]]
    con = sqlite3.connect(DB)
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    for r in rows[:n]:
        a = analyze(r, con)
        print("=" * 92)
        print("%s %s | cls=%s | old=%s | gt_in_cit=%s gap=%s" % (
            r["sample_id"], r["sub_id"], r["cls"], (r.get("support") or {}).get("supported"),
            a["gt_in_cits"], a["gap_abstain"]))
        print("Q: " + r["q"][:88])
        print("  subst=%d sup_gt=%d => supported=%s" % (a["n_subst"], a["n_sup_gt"], a["supported"]))
        for s in a["sentences"]:
            tag = "hdr" if s["heading_only"] else ("OK " if s["cov_gt"] >= 0.35 and s["num_gt"] and s["model_gt"] else "NO ")
            print("   [%s] gt=%.2f cit=%.2f num=%s mdl=%s | %s" % (
                tag, s["cov_gt"], s["cov_cit"], s["num_gt"], s["model_gt"], s["sentence"][:66]))
    con.close()

if __name__ == "__main__":
    main()
