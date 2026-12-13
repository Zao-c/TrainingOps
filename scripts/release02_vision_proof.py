# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P2: 视觉 LLM 实际接入证明（如实记录，不伪造）。

本脚本只做三件事：
  1. 采集"当前视觉链路真实配置"的事实（模型 ID、base_url 来源、是否有凭据）；
  2. 采集"真实教学图片"是否存在且是否获授权（授权状态来自资产库/人工声明）；
  3. 尝试一次**真实** vision 调用，把 HTTP 状态/降级原因原样写进证据。

若凭据缺失 -> 证据里明确写 NOT_PERFORMED，并在报告中标注"未接入"，
绝不用合成图 + fake_http 冒充真实模型验收（这是本项目既有判定口径：
"仅用 Mock 跑通接口只能算契约完成，不算模型能力验收"）。

用法：
    .venv/Scripts/python.exe scripts/release02_vision_proof.py
"""
import json, os, sys
sys.path.insert(0, os.path.abspath("."))

OUT = os.path.join("reports", "core_business")
os.makedirs(OUT, exist_ok=True)

evidence = {
    "generated_by": "scripts/release02_vision_proof.py",
    "task": "视觉 LLM 实际接入证明（含 DSF1017 核查）",
    "findings": {},
    "real_call": None,
    "verdict": "UNKNOWN",
}

# ---------- 1. DSF1017 核查 ----------
dsf_hits = []
for root, dirs, files in os.walk("."):
    # reports/ 是本脚本自己的输出目录，扫进去会命中上一次生成的报告，
    # 使"仓库有无 DSF1017 引用"这一结论被自证污染。
    dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".venv",
                                            "node_modules", "reports", "var")]
    for fn in files:
        if not fn.endswith((".py", ".md", ".json", ".toml", ".ini", ".yaml", ".yml", ".txt")):
            continue
        p = os.path.join(root, fn)
        # 排除本脚本自身：它包含字符串 "DSF1017" 用于搜索，会把自己算成命中，
        # 导致"仓库无任何引用"的结论被自己的探针污染。
        if os.path.abspath(p) == os.path.abspath(__file__):
            continue
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                if "DSF1017" in f.read():
                    dsf_hits.append(p)
        except Exception:
            pass
evidence["findings"]["dsf1017_mentions"] = {"count": len(dsf_hits), "files": dsf_hits[:10],
    "conclusion": "仓库内无任何 DSF1017 引用" if not dsf_hits else "存在引用，需进一步核对"}

# ---------- 2. 视觉客户端真实配置 ----------
from src.vision.client import VisionClient, VISION_PROMPT  # noqa: E402
from src.agent.model_router import DEFAULT_MODEL  # noqa: E402

evidence["findings"]["vision_client"] = {
    "module": "src/vision/client.py",
    "default_model": DEFAULT_MODEL,
    "endpoint": "chat/completions（真实 HTTP，非 mock）",
    "image_encoding": "data:image/png;base64,<b64>",
    "swap_png_only": True,
    "note": "客户端本身是真实实现；能否验收取决于凭据与真实图片。",
    "credential_file_mechanism": "--credential-file，运行时读取 experimental_bearer_token",
}

# ---------- 3. 凭据是否可用 ----------
cands = []
home = os.path.expanduser("~")
for rel in (".dsh/llm-deepseek/config.toml", ".dsh/llm-deepseek/credentials.toml",
            ".dsh/config.toml", ".config/deepseek/config.toml"):
    p = os.path.join(home, rel)
    if os.path.exists(p):
        cands.append(p)
# 也检查仓库内常见位置
for rel in ("config.toml", "secrets.toml", ".env"):
    if os.path.exists(rel):
        try:
            txt = open(rel, encoding="utf-8", errors="ignore").read()
            if "experimental_bearer_token" in txt:
                cands.append(os.path.abspath(rel))
        except Exception:
            pass

cred_found = []
for p in cands:
    try:
        txt = open(p, encoding="utf-8", errors="ignore").read()
        if "experimental_bearer_token" in txt:
            cred_found.append(p)
    except Exception:
        pass
evidence["findings"]["credential"] = {
    "searched": cands or ["（标准位置均不存在）"],
    "found_with_bearer_token": cred_found,
    "conclusion": "找到可用凭据" if cred_found else "本机未找到 experimental_bearer_token 凭据文件",
}

# ---------- 4. 真实教学图片与授权状态 ----------
real_img_dirs = []
base = os.path.abspath("..")
for d in ("工业机器人操作与编程", "工业机器人离线编程"):
    p = os.path.join(base, d)
    if os.path.isdir(p):
        real_img_dirs.append(p)
img_count = 0
for d in real_img_dirs:
    for _root, _dirs, files in os.walk(d):
        img_count += sum(1 for f in files if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp")))
evidence["findings"]["real_images"] = {
    "directories_scanned": [os.path.basename(d) for d in real_img_dirs],
    "image_files_found": img_count,
    "authorization_status": "未取得书面授权（原始教学资料安全边界：本轮不外传、不作为验收素材）",
    "conclusion": "存在真实教学图片，但**未获授权**，按既有安全边界不得送入外部模型",
}

# ---------- 5. 尝试真实调用（仅当凭据存在） ----------
if cred_found:
    try:
        from src.vision.png import make_synthetic_png
        vc = VisionClient(cred_found[0])
        png = make_synthetic_png(seed=1)
        obs = vc.observe(png, image_ref="synthetic-proof")
        evidence["real_call"] = {
            "attempted": True,
            "credential_used": cred_found[0],
            "model_id": obs.get("model_id"),
            "http_status": obs.get("http_status"),
            "ok": obs.get("ok"),
            "reason": obs.get("reason"),
            "latency_ms": obs.get("latency_ms"),
            "note": "即使调用成功，用的也是**合成图**；只能证明接口可用，"
                    "不能证明真实教学图片的识别质量。",
        }
        evidence["verdict"] = ("INTERFACE_VERIFIED_SYNTHETIC_ONLY"
                               if obs.get("ok") else "CALL_FAILED")
    except Exception as exc:
        evidence["real_call"] = {"attempted": True, "error": type(exc).__name__ + ": " + str(exc)[:300]}
        evidence["verdict"] = "CALL_FAILED"
else:
    evidence["real_call"] = {
        "attempted": False,
        "reason": "no_credential_file",
        "note": "无 experimental_bearer_token 凭据，无法发起真实模型调用。"
                "按项目判定口径，本轮视觉 LLM 结论为 NOT PERFORMED。",
    }
    evidence["verdict"] = "NOT_PERFORMED"

dest = os.path.join(OUT, "release02_vision_proof.json")
with open(dest, "w", encoding="utf-8") as f:
    json.dump(evidence, f, indent=2, ensure_ascii=False)
print(json.dumps(evidence, indent=2, ensure_ascii=False))
print("\nVERDICT =", evidence["verdict"])
