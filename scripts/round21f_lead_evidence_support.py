# -*- coding: utf-8 -*-
"""Round 21-F / Lead: 句子级证据支持性评测（E-G6 严格口径）。

为什么需要新口径
----------------
官方 E-G6（gt_support_rate = 33/69 = 47.83%）的判据是：
「答案正文里存在 >=12 字的连续片段出现在 GT 上下文中」。
这是**弱判据**：
  * 12 字片段可能只是标题、术语、列表标签；
  * 它衡量"答案抄到了 GT 的话"，不衡量"引用能证明结论"；
  * 抽取式答案的正文本来就来自引用 chunk，字符重叠必然高，
    用它当"引用支持率"会虚高。

本口径改成**结论句 × 引用要素**级：
  1. 把答案正文切成结论句，剔除标题式片段（无断言）；
  2. 每个结论句必须在**被引用的 chunk** 中找到支撑：
     - 数值/单位 token 全部一致（不许改值、换单位）
     - 型号 token 全部一致
     - 条件限定词（当/若/前提/时...）不被丢弃
     - 术语 bigram 覆盖达阈值
  3. 只要有一个结论句不被支撑，该子问题判"不支持"。

输出四类不一致，便于定位资料缺口。
"""
from __future__ import annotations
import json, os, re, sqlite3, sys
sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "assets", "real", "library.db")
ART = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-answers-v2-grounded.json")
OUT = os.path.join(ROOT, "reports", "phase-05", "round21f-lead-evidence-support.json")

_CITE = re.compile(r"(第\s*\d+\s*页|unit_index\s*=|（PDF 页码|\.pdf|\.docx|\.pptx|依据：|【转换副本】)")
MARK = re.compile(r"^[①②③④⑤⑥⑦⑧⑨⑩\d\.\、\s◼■●・\-—]+")
NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:[a-zA-ZΩμ]+|%|％|V|A|mA|kV|mV|Hz|ms|ns|s|W|Ω|℃|度|伏|安|瓦|欧|赫|秒|分|米|m|mm|cm|页|个|条|种|项|次|倍|步|级|位|只|片|组|类|端|极)")
MODEL = re.compile(r"\b(?:[A-Z]{1,4}\d{2,5}[A-Z]?|\d+[A-Z]{2,}\d*|CD\d{4,5}|74LS\d+|CC\d{4,5}|GTO|IC\d+[a-z]?)\b")
COND = re.compile(r"(当|若|如果|前提|条件|情况下|时|需|必须|应)")
VERB = re.compile(r"(是|为|称为|包括|包含|由|有|应|需|必须|可|能|要|采用|使用|表示|分为|构成|等于|大于|小于|一般|左右|以内|以上|叫作|即|指|属于|对应|落在|处于|导通|截止|显示|检查|测试|测量|排查|查|不得|只能)")


def norm(s):
    return re.sub(r"[\s\u3000]+", "", str(s or ""))


def bigrams(s):
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s or ""))
    return set(s[i:i + 2] for i in range(max(0, len(s) - 1)))


def toks(rx, s):
    return set(m.group(0).replace(" ", "") for m in rx.finditer(str(s or "")))


def strip_sources(text):
    t = str(text or "")
    for p in ("依据当前课次已授权资料：", "按子问题分别回答：", "根据已授权资料，"):
        t = t.replace(p, "")
    keep = [p.strip() for p in re.split(r"[；\n]", t) if p.strip() and not _CITE.search(p)]
    return " ".join(keep).strip()


def split_sentences(body):
    out = []
    for p in re.split(r"[。！？；\n]+", body):
        p = MARK.sub("", p.strip())
        if len(norm(p)) >= 4:
            out.append(p)
    return out


def load_chunks(con, ids):
    out = {}
    for cid in ids:
        if not cid:
            continue
        b = str(cid)[5:] if str(cid).startswith("REAL-") else str(cid)
        if "-" not in b:
            continue
        doc, unit = b.rsplit("-", 1)
        try:
            u = int(unit)
        except ValueError:
            continue
        r = con.execute(
            "select heading, body_text, notes_text from contexts where doc_id=? and unit_index=?",
            (doc, u)).fetchone()
        if r:
            out[cid] = {"heading": r[0] or "", "text": ((r[1] or "") + " " + (r[2] or "")).strip()}
    return out


def is_heading_only(s):
    n = norm(s)
    if len(n) <= 10 and not VERB.search(s):
        return True
    if n.startswith(("一、", "二、", "三、", "四、", "五、")):
        return True
    return False


def analyse(row, con):
    raw = str(row.get("answer") or "")
    body = strip_sources(raw)
    sents = split_sentences(body)
    cits = [c for c in (row.get("citation_ids") or []) if c]
    gts = [g for g in (row.get("gt") or []) if g]
    cmap = load_chunks(con, list(dict.fromkeys(cits + gts)))

    cit_text = " ".join(cmap[c]["text"] + " " + cmap[c]["heading"] for c in cits if c in cmap)
    cit_bg = bigrams(cit_text)

    issues = {"number": [], "model": [], "condition": [], "irrelevant": []}
    subst = []
    sup = []
    for s in sents:
        if is_heading_only(s):
            continue
        subst.append(s)
        sn, sm = toks(NUM, s), toks(MODEL, s)
        ok = True
        # (a) 数值/单位一致性
        miss_n = sn - toks(NUM, cit_text)
        if miss_n:
            issues["number"].append({"sentence": s[:60], "missing": sorted(miss_n)[:4]})
            ok = False
        # (b) 型号一致性
        miss_m = sm - toks(MODEL, cit_text)
        if miss_m:
            issues["model"].append({"sentence": s[:60], "missing": sorted(miss_m)[:4]})
            ok = False
        # (c) 条件限定词不被丢弃
        sc = set(m.group(0) for m in COND.finditer(s))
        if sc and not sc & set(m.group(0) for m in COND.finditer(cit_text)):
            issues["condition"].append({"sentence": s[:60], "lost": sorted(sc)[:4]})
            ok = False
        # (d) 术语级相关性（bigram 覆盖）
        sb = bigrams(s)
        cov = (len(sb & cit_bg) / len(sb)) if sb else 0.0
        if cov < 0.30:
            issues["irrelevant"].append({"sentence": s[:60], "bigram_cov": round(cov, 3)})
            ok = False
        if ok:
            sup.append(s)

    supported = bool(subst) and len(sup) == len(subst)
    return {
        "sample_id": row["sample_id"], "sub_id": row["sub_id"],
        "q": row.get("q"), "cls": row.get("cls"),
        "n_sent_total": len(sents), "n_subst": len(subst), "n_supported": len(sup),
        "supported": supported,
        "unsupported_sentences": [s for s in subst if s not in sup][:5],
        "issues": {k: v[:3] for k, v in issues.items() if v},
        "issue_counts": {k: len(v) for k, v in issues.items()},
    }


def main():
    d = json.load(open(ART, encoding="utf-8"))
    rows = [r for r in d["rows"] if r["answerable"]]
    con = sqlite3.connect(DB)
    results = [analyse(r, con) for r in rows]
    con.close()

    n = len(results)
    sup_n = sum(1 for r in results if r["supported"])
    agg_issues = {"number": 0, "model": 0, "condition": 0, "irrelevant": 0}
    for r in results:
        for k, v in r["issue_counts"].items():
            agg_issues[k] += v

    official = {"numerator": 33, "denominator": 69, "value": 0.4783}
    out = {
        "generated_for": "Round 21-F / RAG-ANSWER-QUALITY-06 (Lead)",
        "purpose": "句子级证据支持性评测：每个结论句必须在被引用 chunk 中找到要素级支撑",
        "data": {"artifact": os.path.basename(ART), "n_answerable": n},
        "criterion": {
            "unit": "结论句（剔除标题式片段）",
            "requires": [
                "数值/单位 token 全部出现在被引用 chunk 中（不得改值）",
                "型号 token 全部出现",
                "条件限定词不丢失",
                "术语 bigram 覆盖率 >= 0.30",
            ],
            "item_supported": "全部结论句均被支撑才计为支持",
        },
        "result": {
            "supported": sup_n, "total": n,
            "rate": round(sup_n / n, 4) if n else 0,
            "official_gt_support": official,
            "delta_vs_official": round(sup_n / n - official["value"], 4) if n else 0,
        },
        "four_class_issues": agg_issues,
        "issue_legend": {
            "number": "数值/单位与被引用 chunk 不一致",
            "model": "型号与被引用 chunk 不一致",
            "condition": "条件限定词在答案中丢失或与 chunk 不符",
            "irrelevant": "术语级相关但结论不相关（bigram 覆盖不足）",
        },
        "records": results,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== 句子级证据支持性（E-G6 严格口径） ===")
    print("  支持: %d/%d = %.4f" % (sup_n, n, sup_n / n if n else 0))
    print("  官方 GT 支持率: 33/69 = 0.4783")
    print("  差值: %+.4f" % ((sup_n / n - 0.4783) if n else 0))
    print("  四类不一致（句子级计数）:")
    for k, v in agg_issues.items():
        print("    %-12s %d" % (k, v))
    print("saved:", OUT)


if __name__ == "__main__":
    main()
