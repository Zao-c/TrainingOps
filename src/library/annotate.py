"""教学标注 / Annotation: local rules first, vision models only after screening.

两条路径，界限分明：

  local_rule   纯本地、确定性、免费。用上下文（课程/章节/页标题/知识点/尺寸/配色）
               生成「这张图能干什么用」的标注。不联网，任何素材都可用。
  vision       调用真实视觉模型（src.vision.VisionClient）读图并生成描述。
               **必须先过敏感检查**：
                 1) 源文档文本敏感结论必须是 SAFE（不是 NEEDS_REVIEW/BLOCKED）
                 2) 图片本身要过本机启发式检查（肤色占比 / 是否纯色底）
                 3) 调用方必须显式传入 allow_external=True
               任何一条不满足就不发送，并记录 skip 原因——绝不静默外发。

诚实边界：图片里的人脸、工牌、手写字，本机无法可靠识别。肤色启发式只能
降低风险，不能证明安全；因此默认 allow_external=False，人工确认后才开。
"""
from __future__ import annotations
from src.prompts.registry import get as _get_prompt
_TEACHING_SPEC = _get_prompt("teaching_annotate")
from src.shared.timeutil import now_local_plain

import colorsys
import io
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .db import dumps, init_db
from .search import Library

# 尺寸/构图 -> 教学用途建议（规则，可解释）
USE_BY_SIZE = {
    "hero": "整页大图：可直接作为新课件封面页或章节引导页",
    "figure": "正文配图：适合放在讲解页右侧或下方作示意",
    "icon": "小图标：适合做流程步骤标记或图例，不单独成页",
    "unknown": "尺寸未知：建议人工确认后再决定用途",
}

# 肤色启发式的边界值，全部来自在真实素材上的实测（不是拍脑袋）：
#   * 纯 RGB 阈值会把「橙色工业机器人渲染图」判成 28.6% 肤色（整台机器人是橙的）、
#     把「桃色流程框示意图」判成 44.8%、把机床照片的橙色拖链判成 7.4%。
#   * 加入 HSV 饱和度/明度约束后仍有桃色示意图误报，因为它的颜色本身就接近肤色。
#   * 最终判据看三个量的组合（实测值对照）：
#         图片                     肤色占比  最大色块  肤色亮度标准差
#         桃色流程示意图            0.448    0.376     8.7   <- 扁平色块，无真实人像
#         手持示教器照片            0.200    0.127    29.5   <- 真人手部
#         按下急停按钮的手          0.171    0.161    34.2   <- 真人手部
#         橙色机器人渲染图          0.059    0.024    28.2   <- 大面积橙色但不是人
#     真人皮肤有明暗过渡（标准差高）且连成片；纯色示意图标准差低。
SKIN_LOW = 0.06
SKIN_HIGH = 0.10
SKIN_CLUSTER_MIN = 0.05        # 最大连通肤色块至少占画面 5%
SKIN_LUM_STD_MIN = 18.0        # 肤色像素亮度标准差，低于此视为纯色块

SKIN_HSV_HUE = ((0.0, 0.11), (0.94, 1.0))    # 0~40° 与 338~360°
SKIN_SAT_RANGE = (0.15, 0.65)
SKIN_VAL_RANGE = (0.25, 0.98)


# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_local_plain()


@dataclass
class ImageScreen:
    status: str                 # SAFE / NEEDS_REVIEW / BLOCKED / 未检查
    skin_ratio: float
    unique_colors: int
    is_flat: bool
    reason: str = ""
    skin_cluster: float = 0.0
    skin_lum_std: float = 0.0

    def to_dict(self) -> Dict[str, object]:
        return {"status": self.status, "skin_ratio": round(self.skin_ratio, 4),
                "unique_colors": self.unique_colors, "is_flat": self.is_flat,
                "skin_cluster": round(self.skin_cluster, 4),
                "skin_lum_std": round(self.skin_lum_std, 1),
                "reason": self.reason}


def screen_image(path: str) -> ImageScreen:
    """本机图片启发式检查（不联网）。

    肤色占比高 -> 可能有人物照片 -> NEEDS_REVIEW（需要人工看图确认后再外发）。
    纯色/极低色彩数 -> 可能是空白或占位图，标注价值低。
    """
    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover
        return ImageScreen("未检查", 0.0, 0, False, "Pillow missing: " + str(exc))
    if not path or not os.path.exists(path):
        return ImageScreen("未检查", 0.0, 0, False, "file not found")
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((160, 160))
            pixels = list(im.getdata())
    except Exception as exc:
        return ImageScreen("未检查", 0.0, 0, False, type(exc).__name__ + ": " + str(exc))
    total = max(1, len(pixels))
    skin_px = [p for p in pixels if _is_skin(*p)]
    ratio = len(skin_px) / total
    colors = len(set(pixels))
    is_flat = colors <= 8
    lum = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in skin_px]
    lum_std = (sum((x - sum(lum) / len(lum)) ** 2 for x in lum) / len(lum)) ** 0.5 if lum else 0.0
    cluster = _largest_skin_cluster(im)
    if ratio >= SKIN_LOW and cluster >= SKIN_CLUSTER_MIN and lum_std >= SKIN_LUM_STD_MIN:
        status = "NEEDS_REVIEW"
        reason = ("肤色占比 %.1f%%、最大肤色块 %.1f%%、亮度波动 %.0f：疑似真人皮肤，"
                  "需人工看图后再决定是否外发" % (ratio * 100, cluster * 100, lum_std))
    elif ratio >= SKIN_HIGH and lum_std >= SKIN_LUM_STD_MIN:
        status = "NEEDS_REVIEW"
        reason = "肤色占比 %.1f%% 且亮度有波动：可能有人像，建议人工确认" % (ratio * 100)
    elif is_flat:
        status, reason = "SAFE", "纯色/扁平图，无敏感内容特征"
    else:
        status, reason = "SAFE", "未发现人物或敏感特征"
    return ImageScreen(status, ratio, colors, is_flat, reason, cluster, lum_std)


def _is_skin(r: int, g: int, b: int) -> bool:
    """RGB 阈值 + HSV 约束。RGB 负责"像暖色"，HSV 排除过饱和的工业橙和暗部。"""
    if not (r > 95 and g > 40 and b > 20 and r > g and r > b
            and (r - min(g, b)) > 15 and abs(r - g) > 15):
        return False
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    if not (SKIN_SAT_RANGE[0] <= s <= SKIN_SAT_RANGE[1]):
        return False
    if not (SKIN_VAL_RANGE[0] <= v <= SKIN_VAL_RANGE[1]):
        return False
    return any(lo <= h <= hi for lo, hi in SKIN_HSV_HUE)


def _largest_skin_cluster(im) -> float:
    """80×80 网格上的最大连通肤色块占比（4 邻接）。真人皮肤总是连成一片。"""
    grid = 80
    small = im.resize((grid, grid))
    mask = [_is_skin(r, g, b) for r, g, b in small.getdata()]
    seen = bytearray(len(mask))
    best = 0
    for start in range(len(mask)):
        if not mask[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        size = 0
        while stack:
            j = stack.pop()
            size += 1
            y, x = divmod(j, grid)
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                ny, nx = y + dy, x + dx
                if 0 <= ny < grid and 0 <= nx < grid:
                    k = ny * grid + nx
                    if mask[k] and not seen[k]:
                        seen[k] = 1
                        stack.append(k)
        if size > best:
            best = size
    return best / float(grid * grid)


# ---------------------------------------------------------------- local rules
# 真实语料里有一批页标题没有信息量：EMF 转换出来的「2/5」「3/5」、只有页码的页。
# 这些当标签等于没标，所以退回正文首句。
_USELESS_HEADING = re.compile(r"^[\s\d/／.、\-—()（）第页Pp]*$")


def _useful_heading(heading: str) -> str:
    h = (heading or "").strip()
    if len(h) < 4 or _USELESS_HEADING.match(h):
        return ""
    return h


def _first_clause(body: str, limit: int = 24) -> str:
    """取正文第一个有信息量的短句当标签（正文往往以标题开头）。"""
    for part in re.split(r"[。！？!?\n]", body or ""):
        part = part.strip(" \t·、，,;；:：")
        if len(part) >= 4 and not _USELESS_HEADING.match(part):
            if len(part) <= limit:
                return part
            # 截断时退到最近的空格，避免把「机器人生产线设」这种词切一半
            cut = part[:limit]
            sp = cut.rfind(" ")
            return (cut[:sp] if sp >= limit // 2 else cut).strip() + "…"
    return ""


def local_annotation(lib: Library, asset_id: str, *,
                     material_scope: Any) -> Optional[Dict[str, Any]]:
    """基于入库上下文生成确定性标注（不联网）。

    material_scope（RAG-AUTHZ-HARDEN-03）：必填关键字。本函数只在**离线标注
    工具**里被调用（scripts/library/annotate_all.py），那边传
    internal_scope("...")；Library.asset() 的 scope 参数已是必填，不传就报错，
    因此不存在「标注时顺手读到全库」的隐性路径。
    """
    d = lib.asset(asset_id, material_scope=material_scope)
    if d is None:
        return None
    size_kind = d.get("size_kind") or "unknown"
    heading = d.get("heading") or ""
    section = d.get("section") or ""
    course = d.get("course_code") or ""
    kps: List[str] = list(d.get("knowledge_points") or [])
    w, h = d.get("width_px") or 0, d.get("height_px") or 0
    orientation = "横图" if w >= h else "竖图"
    # 标签优先用页标题：教师检索时想找的是「三端稳压器的封装与引脚」这种内容，
    # 而不是「ELEC · 未分章」这种分类名。分类名只是兜底。
    body = " ".join((d.get("body_text") or "").split())
    label = _useful_heading(heading) or _first_clause(body) or \
        " · ".join([b for b in (course, section) if b]) or (kps[0] if kps else "未分类素材")
    desc_parts = []
    if heading:
        desc_parts.append("出自《%s》" % heading)
    # ext 在库里已经是 ".png" 这种带点的形式，不能再 splitext 一次（会得到空串）
    fmt = (d.get("ext") or "").lstrip(".").upper() or "未知格式"
    desc_parts.append("%s，%d×%d 像素，%s" % (orientation, w, h, fmt))
    if kps:
        desc_parts.append("关联知识点：" + "、".join(kps[:5]))
    # 图片所在页的正文/讲稿是「这张图在讲什么」最可靠的本地证据，比任何猜测都强。
    if body:
        desc_parts.append("同页文述：" + body[:80])
    use = USE_BY_SIZE.get(size_kind, USE_BY_SIZE["unknown"])
    if section:
        use += "；所属章节「%s」" % section
    return {
        "method": "local_rule",
        "model": "rules-v1",
        "label": label,
        "description": "，".join([p for p in desc_parts if p]),
        "teaching_use": use,
        "confidence": 0.35,
        "raw": {"size_kind": size_kind, "knowledge_points": kps, "section": section},
    }


def apply_local_rules(db_path: str, *, limit: Optional[int] = None,
                      material_scope: Any) -> int:
    """为所有还没有 local_rule 标注的素材生成规则标注。返回新增条数。

    material_scope（RAG-AUTHZ-HARDEN-03）：必填关键字。离线全库维护工具传
    internal_scope("...")；这是唯一能让本函数读到全库的显式凭据。
    """
    lib = Library(db_path)
    con = lib.con
    rows = con.execute(
        "select a.asset_id from assets a where not exists("
        " select 1 from annotations n where n.asset_id=a.asset_id and n.method='local_rule')"
        + (" limit %d" % int(limit) if limit else "")).fetchall()
    added = 0
    for r in rows:
        ann = local_annotation(lib, r["asset_id"], material_scope=material_scope)
        if not ann:
            continue
        _upsert(con, r["asset_id"], ann)
        added += 1
    con.commit()
    lib.close()
    return added


def _upsert(con, asset_id: str, ann: Dict[str, Any]) -> None:
    occ = con.execute("select doc_id, slide_index from occurrences where asset_id=? limit 1",
                      (asset_id,)).fetchone()
    con.execute(
        "INSERT OR REPLACE INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,model,"
        "label,description,teaching_use,confidence,raw_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ann_%s_%s" % (asset_id, ann["method"]), asset_id,
         occ["doc_id"] if occ else None, occ["slide_index"] if occ else None,
         ann["method"], ann.get("model", ""), ann.get("label", ""), ann.get("description", ""),
         ann.get("teaching_use", ""), float(ann.get("confidence") or 0.0),
         dumps(ann.get("raw") or {}), _now()))


# ---------------------------------------------------------------- vision path
@dataclass
class VisionCandidate:
    asset_id: str
    store_path: str
    doc_sensitive: str
    image_screen: ImageScreen
    eligible: bool
    reason: str


def plan_vision_batch(lib: Library, *, limit: int = 20,
                      min_bytes: int = 20000) -> List[VisionCandidate]:
    """挑出「理论上可以送视觉模型」的素材，并给出每个的判定理由。"""
    rows = lib.con.execute(
        "select a.asset_id, a.store_path, a.byte_count, a.width_px, a.ext, d.sensitive_status "
        "from assets a join occurrences o using(asset_id) join documents d on d.doc_id=o.doc_id "
        "where a.byte_count >= ? and not exists(select 1 from annotations n "
        "where n.asset_id=a.asset_id and n.method='vision') "
        "group by a.asset_id order by a.byte_count desc limit ?", (min_bytes, limit)).fetchall()
    out: List[VisionCandidate] = []
    for r in rows:
        screen = screen_image(r["store_path"] or "")
        doc_sens = r["sensitive_status"] or "未检查"
        reasons = []
        ok = True
        if doc_sens != "SAFE":
            ok = False
            reasons.append("源文档敏感结论=%s（需人工复核）" % doc_sens)
        if screen.status != "SAFE":
            ok = False
            reasons.append("图片启发式=%s（%s）" % (screen.status, screen.reason))
        if not r["store_path"] or not os.path.exists(r["store_path"]):
            ok = False
            reasons.append("对象库文件缺失")
        ext = (r["ext"] or "").lower()
        if ext in (".emf", ".wmf"):
            # 真实失败：矢量 EMF 直接发出去被模型端点以 http 400 拒绝，
            # 必须先栅格化成 PNG 才能外发，这里不假装它"可发"。
            ok = False
            reasons.append("格式 %s 视觉模型不支持，需先转 PNG" % ext)
        out.append(VisionCandidate(
            asset_id=r["asset_id"], store_path=r["store_path"] or "",
            doc_sensitive=doc_sens, image_screen=screen, eligible=ok,
            reason="；".join(reasons) if reasons else "通过检查，可外发"))
    return out


# W3: Prompt 正文已外置到 src/prompts/teaching_annotate.py。
# 保留这个名字作为兼容导入面。
# W3: Prompt 正文已外置到 src/prompts/teaching_annotate.py。
# 保留这个名字作为兼容导入面。
TEACHING_PROMPT = _TEACHING_SPEC.text



_TRANSIENT_VISION = {"empty_model_response", "observation_not_json", "timeout"}


def run_vision_batch(db_path: str, credential_file: str, *, limit: int = 10,
                     allow_external: bool = False, client=None,
                     material_scope: Any) -> Dict[str, Any]:
    """真实调用视觉模型；默认关闭外发。

    material_scope（RAG-AUTHZ-HARDEN-03）：必填关键字。本函数是**离线维护路径**，
    由 scripts/library/vision_batch.py 传 internal_scope(...)；检索/请求路径不调用它。
    """
    lib = Library(db_path)
    report: Dict[str, Any] = {"requested": limit, "sent": 0, "succeeded": 0, "failed": 0,
                              "skipped": [], "errors": []}
    if not allow_external:
        report["skipped"].append({"reason": "allow_external=False：默认不向外部模型发送任何内容"})
        lib.close()
        return report
    cands = plan_vision_batch(lib, limit=limit)
    eligible = [c for c in cands if c.eligible]
    for c in cands:
        if not c.eligible:
            report["skipped"].append({"asset_id": c.asset_id, "reason": c.reason})
    if not eligible:
        lib.close()
        return report
    if client is None:
        from ..vision.client import make_vision_client
        client = make_vision_client(credential_file, prompt=TEACHING_PROMPT)
    for c in eligible:
        try:
            with open(c.store_path, "rb") as fh:
                blob = fh.read()
        except OSError as exc:
            report["failed"] += 1
            report["errors"].append({"asset_id": c.asset_id, "error": str(exc)})
            continue
        report["sent"] += 1
        obs = client.observe(blob, image_ref=c.asset_id)
        # 真实观测到的偶发失败：空响应、非严格 JSON。它们不是确定性错误，
        # 重试一次能救回大部分；真正的 4xx（格式/尺寸）不重试，避免白花时间。
        attempts = 1
        while not obs.get("ok") and obs.get("reason") in _TRANSIENT_VISION and attempts < 2:
            attempts += 1
            obs = client.observe(blob, image_ref=c.asset_id)
        if not obs.get("ok"):
            report["failed"] += 1
            report["errors"].append({"asset_id": c.asset_id, "reason": obs.get("reason"),
                                     "attempts": attempts})
            continue
        ann = _vision_to_annotation(obs, lib, c.asset_id,
                                    material_scope=material_scope)
        _upsert(lib.con, c.asset_id, ann)
        report["succeeded"] += 1
    lib.con.commit()
    lib.close()
    return report


def _vision_to_annotation(obs: Dict[str, Any], lib: Library, asset_id: str, *,
                          material_scope: Any) -> Dict[str, Any]:
    """把一次视觉观测落成标注行。

    material_scope（RAG-AUTHZ-HARDEN-03）：必填关键字，直接透传给
    local_annotation()——那里要读 Library.asset()，而它的 material_scope 已是
    必填参数，漏传就是 TypeError（视觉标注批次一跑就炸）。
    这是离线维护路径，上游 scripts/library/vision_batch.py 传 internal_scope(...)。
    """
    objs = [str(x) for x in (obs.get("visible_objects") or [])][:6]
    colors = [str(x) for x in (obs.get("colors") or [])][:4]
    hazards = [str(x) for x in (obs.get("hazard_signals") or [])][:4]
    base = local_annotation(lib, asset_id,
                            material_scope=material_scope) or {"label": "",
                                                                "teaching_use": ""}
    extra = obs.get("extra") or {}
    topic = str(extra.get("teaching_topic") or obs.get("teaching_topic") or "").strip()
    hint = str(extra.get("usage_hint") or obs.get("usage_hint") or "").strip()
    label = topic or base.get("label") or (objs[0] if objs else "视觉标注素材")
    desc = "画面可见：" + ("、".join(objs) if objs else "（模型未识别出具体对象）")
    if topic:
        desc += "；教学主题：" + topic
    if colors:
        desc += "；主色：" + "、".join(colors)
    if hazards:
        desc += "；注意：" + "、".join(hazards)
    if obs.get("uncertainty"):
        desc += "；不确定：" + str(obs["uncertainty"])
    return {
        "method": "vision",
        "model": str(obs.get("model_id") or ""),
        "label": label,
        "description": desc,
        "teaching_use": hint or base.get("teaching_use") or "",
        "confidence": float(obs.get("confidence") or 0.0),
        "raw": {k: obs.get(k) for k in ("visible_objects", "colors", "hazard_signals",
                                        "confidence", "uncertainty", "is_clear",
                                        "latency_ms", "image_sha256_12")}
            | {"teaching_topic": topic, "usage_hint": hint},
    }
