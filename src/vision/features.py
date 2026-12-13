"""Real-vision observations -> SERVER-SIDE suggestion rules (Phase 02 / Round 11).

Business problem
  学生对着设备/现场拍一张图，需要助手先说出「我看到了什么」，再给出一份
  **待人工确认** 的异常记录建议。这里的纪律是：

  * 模型只负责「观察」：看到了什么、有没有危险迹象、有多确定。
    它 NEVER 决定写库、NEVER 决定类别、NEVER 声称设备已停机。
  * 类别/严重度由 **服务端** 用可解释的关键词规则从观察结果推导，
    所以任何一条建议都能对着代码讲清「为什么是这个类别」。
  * 观察失败（HTTP 错、空回复、无法解析、未配置视觉模型）是一等状态：
    系统必须说「我没看清」，绝不允许把看不清当成安全。

Why server-side rules instead of trusting the model category
  模型完全可能把「冒烟」随口说成 category=EQUIPMENT。教师安全队列先按
  category 再按 severity 排序，一个被降级的真实事故会被埋在第 2 页。
  所以模型只说「我看到了什么」，类别由服务端规则 **只升不降** 地推导。

Over-triggering is acceptable, under-reporting is not
  关键词规则会误命中（例如「烟雾报警器」这种教学文本）。误命中最多多出一条
  学生可以 CANCEL 的待确认记录（可逆），漏掉一次真实冒烟不可逆。
"""
from __future__ import annotations
from typing import Any, Dict, List
import re

VISION_SOURCE = "real_vision_model"
VISION_VERSION = "vision-observe-v1"

# 关键危险迹象：命中即按最高严重度处理（火灾/触电/爆炸级别）
_CRITICAL = (
    "冒烟", "烟雾", "明火", "火焰", "起火", "着火", "火花", "电弧",
    "漏电", "触电", "爆炸", "烧焦", "烧黑", "发黑",
    "smoke", "flame", "fire", "spark", "explosion", "arc flash",
    "electric shock", "burning", "burnt",
)
# 一般安全迹象：报警灯/警示标志/急停等
_SAFETY = (
    "报警", "警报", "红灯", "警告", "警示", "急停", "危险", "防护罩", "指示灯",
    "alarm", "warning", "red light", "emergency stop", "hazard", "danger",
    # Round-11: the real model describes an alarm lamp as e.g. "red glowing
    # indicator light". A bare "indicator light" is NOT enough (a normal green
    # power light must not become a safety event); only explicit alarm wording
    # qualifies. "red" + "lamp/light" is handled by the compound rule below.
    "alarm light", "warning light", "alarm lamp", "red lamp", "red light",
)

# 复合规则：颜色 + 灯/指示灯 同时出现才算安全迹象（单独一个灯不算）。
_LAMP_WORDS = ("lamp", "light", "indicator")
_RED_WORDS = ("red", "红")
# 设备本体异常：损坏/变形/裂纹/漏油/松动/夹具/机械臂
_EQUIPMENT = (
    "损坏", "破损", "变形", "裂纹", "断裂", "漏油", "松动", "脱落", "异响",
    "夹具", "机械臂", "电机", "轴承", "皮带", "传感器", "停机", "卡住",
    "damage", "broken", "crack", "leak", "loose", "fixture", "robotic arm",
    "motor", "bearing", "sensor", "jam",
)
# 物料/工艺类
_MATERIAL = ("物料", "工件", "废料", "毛坯", "material", "workpiece", "scrap")
_PROCESS = ("顺序", "步骤", "流程", "工艺", "sequence", "procedure", "process")

ADVISORY_VISION_STOP = (
    "图片里出现可能与设备或人身安全相关的迹象：请立即停止操作，保持安全距离，"
    "并马上联系现场教师确认。这条提醒来自图片文字描述，不代表系统已为您停机或断电。"
)
ADVISORY_VISION_WARN = (
    "图片里有一些值得注意的迹象：如果现场仍有冒烟、异味、异响或异常运动，"
    "请先停止操作并联系现场教师；本条只是待确认提示，不是设备状态结论。"
)
ADVISORY_VISION_UNCLEAR = (
    "这张图片没能给出可靠的识别结果，系统没有据此判断设备是否安全。"
    "如果现场有异常，请立即停止操作并联系现场教师；需要时请补拍一张更清晰的照片。"
)
ADVISORY_VISION_OFF = (
    "本次请求带了图片，但这个运行环境没有接入视觉模型：系统没有看图，"
    "也没有据此判断设备状态，更没有把它当成任何安全结论。"
)


def _strings(value: Any, limit: int = 8) -> List[str]:
    """Normalise an arbitrary model field into a bounded list of short strings."""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = [v for v in value]
    else:
        return []
    out: List[str] = []
    for v in items:
        if isinstance(v, (dict, list)):
            continue
        s = str(v).strip()
        if not s:
            continue
        out.append(s[:80])
        if len(out) >= limit:
            break
    return out


def is_vision_features(features: Any) -> bool:
    """True when these extracted_features came from a real vision observation."""
    return isinstance(features, dict) and features.get("source") == VISION_SOURCE


def _joined(obs: Dict[str, Any]) -> str:
    parts = _strings(obs.get("hazard_signals")) + _strings(obs.get("visible_objects"))
    return " | ".join(p.lower() for p in parts)


_ASCII_TERM = re.compile(r"^[\x20-\x7e]+$")


def _hit(joined: str, term: str) -> bool:
    """Match one vocabulary term inside the joined observation text.

    CJK terms are matched as plain substrings (Chinese has no word spacing).
    ASCII terms are matched on a word boundary with an optional plural, because
    a bare substring test produced a REAL false positive: the screw highlights
    on the synthetic alarm panel were described as "white sparkle marks", and
    "spark" inside "sparkle" escalated a calm panel photo to STOP level.
    """
    if _ASCII_TERM.match(term):
        return re.search(r"\b" + re.escape(term) + r"(s|es)?\b", joined) is not None
    return term in joined


def _matched(joined: str, terms) -> List[str]:
    return [t for t in terms if _hit(joined, t)]


def _red_lamp(joined: str) -> bool:
    """Colour+lamp compound: a lit RED lamp is a safety cue, a bare lamp is not."""
    return any(r in joined for r in _RED_WORDS) and \
        any(l in joined for l in _LAMP_WORDS)


def derive_suggestion(obs: Any) -> Dict[str, Any]:
    """Map an observation to (category, severity, confidence, reason).

    Deterministic and explainable on purpose: the reason string names the exact
    keywords that fired, so a teacher (or the owner) can audit the suggestion.
    """
    if not isinstance(obs, dict) or not obs.get("ok") or obs.get("degraded"):
        return {
            "category": "OTHER", "severity": 1, "confidence": 0.0,
            "basis": "vision_unavailable",
            "reason": "图像识别未完成或已降级：服务端不据此提高类别置信度，"
                      "请以人工判断为准（本建议不构成设备安全结论）。",
        }
    joined = _joined(obs)
    model_conf = 0.0
    try:
        model_conf = float(obs.get("confidence") or 0.0)
    except (TypeError, ValueError):
        model_conf = 0.0
    model_conf = max(0.0, min(1.0, model_conf))

    crit = _matched(joined, _CRITICAL)
    safe = _matched(joined, _SAFETY)
    equip = _matched(joined, _EQUIPMENT)
    mat = _matched(joined, _MATERIAL)
    proc = _matched(joined, _PROCESS)

    if crit:
        cat, sev, rule_conf = "SAFETY", 3, 0.85
        why = "图像观察命中关键危险迹象：" + "/".join(crit[:3])
    elif safe or _red_lamp(joined):
        cat, sev, rule_conf = "SAFETY", 2, 0.75
        why = "图像观察命中安全迹象（报警/警示类）：" + (
            "/".join(safe[:3]) if safe else "red+lamp 复合特征")
    elif equip:
        cat, sev, rule_conf = "EQUIPMENT", 2, 0.65
        why = "图像观察命中设备本体异常迹象：" + "/".join(equip[:3])
    elif mat:
        cat, sev, rule_conf = "MATERIAL", 1, 0.55
        why = "图像观察命中物料/工件迹象：" + "/".join(mat[:3])
    elif proc:
        cat, sev, rule_conf = "PROCESS", 1, 0.50
        why = "图像观察命中流程/顺序迹象：" + "/".join(proc[:3])
    else:
        cat, sev, rule_conf = "OTHER", 1, 0.30
        why = "图像观察没有命中任何危险/设备/物料关键词，保守归类 OTHER（需人工确认）"

    conf = round(min(rule_conf, model_conf) if model_conf > 0 else rule_conf, 2)
    if not bool(obs.get("is_clear", True)):
        conf = round(conf * 0.6, 2)
        why = why + "；但模型自述图像不够清晰，置信度已按 0.6 折减"
    return {"category": cat, "severity": sev, "confidence": conf,
            "basis": "server_rule_on_vision_observation", "reason": why}


def to_extracted_features(obs: Dict[str, Any]) -> Dict[str, Any]:
    """Compact, JSON-serialisable snapshot stored in extracted_features_json.

    Deliberately bounded (max 8 short strings per list, <=200 chars free text):
    the DB column is Text, but a DB/checkpoint row must never grow unbounded.
    Raw image bytes are NEVER stored - only a sha256[:12] fingerprint + a label.
    """
    obs = obs if isinstance(obs, dict) else {}
    suggestion = derive_suggestion(obs)
    out = {
        "source": VISION_SOURCE,
        "version": VISION_VERSION,
        "image_ref": str(obs.get("image_ref") or "")[:128],
        "image_sha256_12": str(obs.get("image_sha256_12") or "")[:12],
        "model_id": str(obs.get("model_id") or "")[:64],
        "ok": bool(obs.get("ok")),
        "degraded": bool(obs.get("degraded")),
        "reason": str(obs.get("reason") or "")[:160],
        "visible_objects": _strings(obs.get("visible_objects")),
        "colors": _strings(obs.get("colors"), limit=6),
        "hazard_signals": _strings(obs.get("hazard_signals")),
        "is_clear": bool(obs.get("is_clear", True)),
        "uncertainty": str(obs.get("uncertainty") or "")[:200],
        "confidence": float(obs.get("confidence") or 0.0),
        "suggested_category": suggestion["category"],
        "suggested_severity": suggestion["severity"],
    }
    return out


def vision_notice(obs: Any) -> Dict[str, Any]:
    """Build a safety notice shaped like src.agent.safety_screen.screen().

    ``tier`` controls whether the write channel escalates (A/B = risky).
    A merely-blurry or missing observation is tier "NONE": the student still
    gets a warning line, but a bad photo must NOT create an anomaly record.
    """
    empty = {"level": "NONE", "tier": "NONE", "advisory": "", "matched": [],
             "category": "", "severity_floor": 0, "suppressed": False,
             "source": "vision", "version": VISION_VERSION}
    if not isinstance(obs, dict) or not obs:
        return empty
    ok = bool(obs.get("ok")) and not bool(obs.get("degraded"))
    if not ok:
        reason = str(obs.get("reason") or "unknown")
        advisory = (ADVISORY_VISION_OFF if reason == "vision_not_configured"
                    else ADVISORY_VISION_UNCLEAR)
        return dict(empty, level="WARN", tier="NONE", advisory=advisory,
                    matched=["vision_degraded"], reason=reason[:160])
    suggestion = derive_suggestion(obs)
    joined = _joined(obs)
    crit = _matched(joined, _CRITICAL)
    if crit:
        return dict(empty, level="STOP", tier="A", advisory=ADVISORY_VISION_STOP,
                    matched=["vision:" + crit[0]], category="SAFETY",
                    severity_floor=3)
    safe = _matched(joined, _SAFETY)
    if not safe and _red_lamp(joined):
        safe = ["red+lamp"]
    equip = _matched(joined, _EQUIPMENT)
    if safe or equip:
        first = (safe or equip)[0]
        return dict(empty, level="WARN", tier="B", advisory=ADVISORY_VISION_WARN,
                    matched=["vision:" + first],
                    category="SAFETY" if safe else "EQUIPMENT", severity_floor=2)
    if not bool(obs.get("is_clear", True)):
        return dict(empty, level="WARN", tier="NONE",
                    advisory=ADVISORY_VISION_UNCLEAR,
                    matched=["vision_unclear"], category=suggestion["category"])
    return empty


_LEVEL_ORDER = {"NONE": 0, "WARN": 1, "STOP": 2}
_TIER_ORDER = {"NONE": 0, "B": 1, "A": 2}


def merge_notice(base: Any, extra: Any) -> Dict[str, Any]:
    """Merge two notices by taking the STRICTER level/tier and concatenating
    advisories (deduplicated). Never downgrades: a text-screened STOP cannot be
    weakened by a calm image, and a STOP image cannot be weakened by calm text."""
    b = dict(base) if isinstance(base, dict) and base else {}
    e = dict(extra) if isinstance(extra, dict) and extra else {}
    if not e:
        return b
    if not b:
        return e
    level = e.get("level") if _LEVEL_ORDER.get(str(e.get("level")), 0) > \
        _LEVEL_ORDER.get(str(b.get("level")), 0) else b.get("level")
    tier = e.get("tier") if _TIER_ORDER.get(str(e.get("tier")), 0) > \
        _TIER_ORDER.get(str(b.get("tier")), 0) else b.get("tier")
    advs: List[str] = []
    for src in (b.get("advisory"), e.get("advisory")):
        s = str(src or "").strip()
        if s and s not in advs:
            advs.append(s)
    out = dict(b)
    out.update({"level": level, "tier": tier, "advisory": "\n".join(advs)})
    out["matched"] = list(b.get("matched") or []) + list(e.get("matched") or [])
    if e.get("category") and not b.get("category"):
        out["category"] = e.get("category")
    if e.get("category") == "SAFETY":
        out["category"] = "SAFETY"
    try:
        out["severity_floor"] = max(int(b.get("severity_floor") or 0),
                                    int(e.get("severity_floor") or 0))
    except (TypeError, ValueError):
        out["severity_floor"] = max(int(b.get("severity_floor") or 0), 1)
    out["suppressed"] = bool(b.get("suppressed")) and bool(e.get("suppressed"))
    return out
