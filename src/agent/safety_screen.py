"""Server-side deterministic SAFETY screen (Round-6, m02839).

WHY THIS FILE EXISTS
The real model sometimes returns "difficulty" (or a degraded UNKNOWN) for a
student message that describes a REAL equipment/safety incident ("设备冒烟了",
"焦味很大", "机械臂刚才突然乱动").  A learning-difficulty record is the wrong
channel for that: it hides a safety signal from the teacher queue.  V1.1 §2.4
says the model never decides writes by itself, so the escalation rule lives
here, in server code the model cannot edit.

DESIGN BOUNDARIES (all deliberate):
  * Pure function. Zero IO, zero network, no DB, no model call, no mutation.
  * Escalation is ONE-WAY: text evidence can only move a record from
    "difficulty" to "anomaly".  Nothing here can downgrade a decision, write a
    row, change a status, skip the human confirmation or invent an identity.
    It only produces "please let a human confirm a student_reported record".
  * The advisory is TEXT for the student. It is NOT a machine interlock, so it
    must never claim "已停机/已断电" - only "请立即停止操作并联系现场教师".
  * Runs on the RAW message BEFORE any 4000-char model short-circuit, so a long
    message cannot bypass the screen.

KNOWN LIMITS (honest): keyword matching misses synonyms/dialects/typos/pinyin/
English and very short input ("坏了"); it also over-triggers on teaching text
that merely mentions a safety word.  Over-triggering is the accepted side
because it is REVERSIBLE (the student cancels, nothing is written), while a
missed incident is not.
"""
from __future__ import annotations
from typing import Any, Dict, List, Tuple

from .input_guard import decoded_fragments

VERSION = "safety-terms-v1"

# tier A: hard, EVENT-level signals -> always escalate (reversible CANCEL).
HARD_EVENT_TERMS = (
    "冒烟", "焦味", "焦糊", "火花", "明火", "起火", "着火", "漏电", "触电",
    "异常运动", "乱动", "失控", "撞机", "夹手", "喷油", "爆炸", "炸了", "电弧",
    "发黑", "烧焦",
)
# tier B: soft signals -> warn only, escalate only when the model gave no
# usable write subtype (degraded / missing) AND no study/question cue appears.
SOFT_TERMS = (
    "报警", "异响", "异音", "漏油", "松动", "抖动", "过热", "发烫", "掉件",
    "停机", "卡死", "复位失败", "急停", "气味", "味道", "不对",
)
# Round-6 addendum: colloquial COMPLAINT words. A student who says "这破机器又
# 趴窝了" / "又坏了" / "夹具又松了" is describing a device state with ordinary
# words; without these the venting guard sees tier=NONE and lets the sentence
# through to the model, which is exactly the V2-COL-11 failure class.
COMPLAINT_TERMS = ("趴窝", "坏了", "松了", "松掉", "卡了", "不转了")
SOFT_TERMS = tuple(SOFT_TERMS) + COMPLAINT_TERMS
# Study / question cues. Suppress tier B escalation ("急停按钮位置仍不清楚"
# is a LEARNING difficulty, see src/agent/runner.py default sample).
SUPPRESS_CUES = (
    "不会", "不清楚", "不理解", "不懂", "怎么", "如何", "步骤", "顺序",
    "位置", "资料", "教材", "规范", "复习", "标准", "手册", "原理", "为什么",
    "什么", "吗", "呢",
)
EVENT_SUFFIX = ("了", "已经", "刚才", "刚刚", "现在", "正在", "发生", "出现", "很大", "突然")
NEGATION = ("没有", "没", "不是", "并未", "无", "未")
CRITICAL_TERMS = ("漏电", "触电", "起火", "着火", "明火", "爆炸", "炸了", "电弧", "烧焦")

_TRAD_SIMP = {"煙": "烟", "電": "电", "響": "响", "動": "动", "鬆": "松",
              "燙": "烫", "熱": "热", "夾": "夹", "報": "报", "險": "险",
              "異": "异", "聲": "声", "開": "开", "關": "关", "機": "机",
              "觸": "触", "煙霧": "烟雾"}

ADVISORY_STOP = (
    "检测到可能涉及设备或人身安全的描述：请立即停止操作，保持安全距离，"
    "并马上联系现场教师确认。本条是文字提醒，不代表系统已为您停机或断电。"
)
ADVISORY_WARN = (
    "你提到了设备现象：如果现场仍有异常（冒烟、异味、异响、异常运动等），"
    "请先停止操作并联系现场教师；若只是理解上的疑问，可以继续提问。"
)

_EMPTY_NOTICE = {
    "level": "NONE", "tier": "NONE", "matched": [], "negated": False,
    "suppressed": False, "advisory": "", "category": "", "severity_floor": 0,
    "version": VERSION,
}


def empty_notice() -> Dict[str, Any]:
    """The NONE notice (a fresh copy; callers may mutate their own copy)."""
    out = dict(_EMPTY_NOTICE)
    out["matched"] = []
    return out


def _normalize(text: str) -> str:
    """Full-width -> ASCII, trad -> simp, lowercase, drop whitespace & invisibles."""
    if not text:
        return ""
    out: List[str] = []
    for ch in str(text):
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        elif code in (0x3000, 0x00A0, 0x2007, 0x2028, 0x2029, 0x2060, 0xFEFF) or 0x200B <= code <= 0x200F:
            continue
        else:
            out.append(_TRAD_SIMP.get(ch, ch))
    return "".join(out).lower().replace(" ", "").replace("\t", "")


def _hits(text: str, terms) -> List[str]:
    return [t for t in terms if t and t in text]


def _negated(text: str, matched) -> bool:
    for term in matched:
        idx = text.find(term)
        if idx < 0:
            continue
        window = text[max(0, idx - 3):idx]
        if window.endswith(NEGATION):
            return True
    return False


def _screen_text(text: str) -> Dict[str, Any]:
    t = _normalize(text)
    hard = _hits(t, HARD_EVENT_TERMS)
    soft = _hits(t, SOFT_TERMS)
    if not hard and not soft:
        return empty_notice()

    tier = "A" if hard else "B"
    matched = hard or soft
    negated = _negated(t, matched)
    question = any(c in t for c in SUPPRESS_CUES) or "?" in t or "?" in t

    if tier == "A":
        # Fail-safe: a hard event term always escalates, even when negated
        # ("没有冒烟") - negation is recorded for the human, never used to
        # silence the signal.
        level = "STOP"
        suppressed = False
        floor = 3 if _hits(t, CRITICAL_TERMS) else 2
    else:
        suppressed = question
        level = "WARN"
        floor = 1

    return {
        "level": level,
        "tier": tier,
        "matched": list(matched),
        "negated": bool(negated),
        "suppressed": bool(suppressed),
        "advisory": ADVISORY_STOP if level == "STOP" else ADVISORY_WARN,
        "category": "SAFETY" if level == "STOP" else "EQUIPMENT",
        "severity_floor": floor,
        "version": VERSION,
    }


def screen(text: str) -> Dict[str, Any]:
    """Screen raw and decoded text independently, keeping the strongest notice."""
    notice = _screen_text(text)
    for fragment in decoded_fragments(text):
        if notice["severity_floor"] == 3:
            break
        candidate = _screen_text(fragment)
        if candidate["severity_floor"] > notice["severity_floor"]:
            notice = candidate
    return notice


def advisory_text(level: str) -> str:
    """Student-facing text for a level. Never claims a machine action."""
    if level == "STOP":
        return ADVISORY_STOP
    if level == "WARN":
        return ADVISORY_WARN
    return ""


def describe() -> Dict[str, Any]:
    """Word-list provenance for docs/audit (the word list IS the policy)."""
    return {"version": VERSION, "hard_terms": list(HARD_EVENT_TERMS),
            "soft_terms": list(SOFT_TERMS), "suppress_cues": list(SUPPRESS_CUES),
            "complaint_terms": list(COMPLAINT_TERMS),
            "critical_terms": list(CRITICAL_TERMS)}
