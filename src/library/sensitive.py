"""敏感信息检查 / Sensitive-content screening (local only, no outbound calls).

用途：判断一份文档的**文本**是否可以送外部模型处理。图片因无法在本机可靠识别
人脸/工牌/学号水印，默认结论为 "未检查"，必须人工复核后才能外发——这一点写在
can_send_external() 里，宁可少发不可误发。

第一版用纯正则，结果在真实技术手册（ABB_RAPID_RW6.pdf，1760 页）上产生了大量
误报：手册里的错误码/十六进制地址是 16~19 位连续数字，被当成银行卡。误报会让
"BLOCKED" 失去可信度，所以第二版加入**校验位验证**：

  * 18 位身份证：GB 11643 加权模 11 校验 + 出生日期合法性
  * 银行卡：Luhn 校验
  * 手机号：1[3-9] 前缀（保持正则，误报率本就低）
  * 学号类弱信号：10~12 位连续数字，只升到 NEEDS_REVIEW

第三版（全量 614 份真实课件跑完后的真实误报驱动，不是预防性洁癖）：

  * 凭据关键字不再「见词即拦」。真实误报是实训课的操作口诀——
    「口令：先关输出，设电压，设限流，接线检查，再开输出。」被判成 BLOCKED，
    把 25 份正常课件挡在外面。新判据要求 关键字 + 分隔符 + **像凭据的值**
    （>=6 字符、含 ASCII 字母数字、不含中文）；password: abc12345 仍命中。
  * 邮箱从 BLOCKED 降到 NEEDS_REVIEW。真实语料里 26 份课件命中的都是教师在
    页脚写的自己的联系方式（「主讲人：陈子傲 / 邮箱：hiaohi@outlook.com」），
    既不是学生个人信息也不是凭据。降级不放行：NEEDS_REVIEW 仍然不外发。

结论分级：
  SAFE          未命中
  NEEDS_REVIEW  只有弱信号（疑似学号/编号、教师联系方式）
  BLOCKED       命中并通过校验的强信号（身份证/手机号/凭据/银行卡）
  未检查        文本为空或未检查

诚实边界：本模块**只检查文本**。图片里的人脸、工牌、手写字一律未检查。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Tuple

# 手机号必须独立成词。真实误报：ABB 手册数值表里的 0-13421772727 被当成手机号。
_PHONE = re.compile(r"(?<![\d\-.,])1[3-9]\d{9}(?![\d\-.,])")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_DIGITS_18 = re.compile(r"(?<![\dA-Za-z])\d{17}[\dXx](?![\dA-Za-z])")
_DIGITS_16_19 = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
# 学号样弱信号也要独立成词：真实误报是「参数范围 0-13421772727 至 32767」，
# 11 位数字被当成学号。边界与 _PHONE 保持一致，另排除前导 0（不像学号/工号）。
_DIGITS_10_12 = re.compile(r"(?<![\d\-.,])(?!0)\d{10,12}(?![\d\-.,])")

_CJK = re.compile(u"[㐀-鿿]")
_CRED_KV = re.compile(
    u"(?:密码|口令|密钥|passwd|password|secret[_-]?key|api[_-]?key|access[_-]?token)"
    r"\s*[:：=]\s*(?P<val>[^\s，。；;,]{6,})", re.I)
# 裸关键字必须紧跟一个「像值」的 token（字母数字混合、>=6 位），否则只是 UI 标签。
# 真实误报是 ABB 手册的「在 Password（密码）框中，输入您要用于登录的密码。」
# 同理不能跨行也不能从单词中间开始：真实误报是系统参数手册里 robotPassword 换行接 500Memory。
_CRED_BARE = re.compile(r"(?<![A-Za-z])(?:passwd|password|secret[_-]?key|api[_-]?key|access[_-]?token)"
    r"[ \t]*[:：=]?[ \t]*(?P<v>[A-Za-z0-9!@#$%^&*._-]{6,})", re.I)
_BEARER = re.compile(r"bearer\s+[A-Za-z0-9._-]{12,}", re.I)
_CARD_CTX = re.compile(u"(卡号|账号|卡|银行|公务卡|信用卡|借记卡|card|account)", re.I)

_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK = "10X98765432"


def valid_id_card(text: str) -> bool:
    """>= 18 位身份证校验：加权和模 11 + 出生日期真实存在。"""
    s = text.upper()
    if len(s) != 18 or not s[:17].isdigit():
        return False
    try:
        birth = date(int(s[6:10]), int(s[10:12]), int(s[12:14]))
    except ValueError:
        return False
    if birth.year < 1900 or birth > date.today():
        return False
    total = sum(int(s[i]) * _ID_WEIGHTS[i] for i in range(17))
    return _ID_CHECK[total % 11] == s[17]


def luhn(number: str) -> bool:
    if not number.isdigit() or not (13 <= len(number) <= 19):
        return False
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass
class SensitiveVerdict:
    status: str                       # SAFE / NEEDS_REVIEW / BLOCKED / 未检查
    hits: List[Dict[str, str]] = field(default_factory=list)
    checked_chars: int = 0

    def summary(self) -> str:
        if not self.hits:
            return self.status
        kinds = sorted({h["kind"] for h in self.hits})
        return self.status + ":" + ",".join(kinds)

    def to_dict(self) -> Dict[str, object]:
        return {"status": self.status, "summary": self.summary(),
                "hits": self.hits, "checked_chars": self.checked_chars}


def screen_text(text: str) -> SensitiveVerdict:
    hits: List[Dict[str, str]] = []
    if not text:
        return SensitiveVerdict(status="未检查", hits=[], checked_chars=0)

    strong = False
    for m in _DIGITS_18.finditer(text):
        if valid_id_card(m.group(0)):
            hits.append({"kind": "id_card_18", "sample": m.group(0)[:4] + "***"})
            strong = True
    for m in _PHONE.finditer(text):
        hits.append({"kind": "phone_cn", "sample": m.group(0)[:3] + "***"})
        strong = True
    for m in _CRED_KV.finditer(text):
        val = m.group("val")
        if _CJK.search(val):
            continue            # 「口令：先关输出…」是操作口诀，不是凭据
        if not re.search(r"[A-Za-z0-9]", val):
            continue
        hits.append({"kind": "credential_kw", "sample": m.group(0)[:4] + "***"})
        strong = True
    for m in _CRED_BARE.finditer(text):
        v = m.group("v")
        if _CJK.search(v):
            continue
        if not (re.search(r"[0-9]", v) and re.search(r"[A-Za-z]", v)):
            continue
        hits.append({"kind": "credential_kw", "sample": m.group(0)[:6] + "***"})
        strong = True
    for m in _BEARER.finditer(text):
        hits.append({"kind": "credential_kw", "sample": m.group(0)[:10] + "***"})
        strong = True
    for m in _DIGITS_16_19.finditer(text):
        if not luhn(m.group(0)):
            continue
        # Luhn 只有 1/10 的随机命中率，真实语料里仍然误报了：ABB RAPID 的
        # `VAR dnum data2 := 2251799813685378;` 是数字字面量，恰好过 Luhn 校验。
        # 因此卡号还必须在上下文中出现「卡/账号/银行卡/card」字样。
        ctx = text[max(0, m.start() - 30):m.end() + 30]
        if not _CARD_CTX.search(ctx):
            continue
        hits.append({"kind": "bank_card", "sample": m.group(0)[:4] + "***"})
        strong = True
    if strong:
        return SensitiveVerdict(status="BLOCKED", hits=hits[:50], checked_chars=len(text))

    for m in _EMAIL.finditer(text):
        hits.append({"kind": "email", "sample": m.group(0)[:3] + "***"})
    for m in _DIGITS_10_12.finditer(text):
        hits.append({"kind": "student_no_like", "sample": m.group(0)[:3] + "***"})
    status = "NEEDS_REVIEW" if hits else "SAFE"
    return SensitiveVerdict(status=status, hits=hits[:50], checked_chars=len(text))


def screen_document(paragraphs, slides=None, pages=None) -> SensitiveVerdict:
    """把正文 + 讲稿 + PDF 每页文字拼起来做一次检查。

    注意：只检查文本。图片里的人脸/工牌/学号水印本机无法可靠识别，
    因此图片资产一律标记「未检查」，不因文本 SAFE 而放行外发。
    """
    parts = list(paragraphs or []) + list(pages or [])
    for s in slides or []:
        parts.append(getattr(s, "title", "") or "")
        parts.extend(getattr(s, "text_items", []) or [])
        parts.append(getattr(s, "notes", "") or "")
    return screen_text("\n".join(parts))


def rescreen_documents(db_path, *, limit=None):
    """用当前规则重扫**已入库文档**的文本，更新 documents.sensitive_status。

    为什么需要：规则改了两版（校验位、凭据值校验、邮箱降级），而库里存的是
    建库当时的结论。不重扫就等于拿旧结论做外发判断。文本不必重新解析——
    contexts 表里已经按单元存了 heading/body/notes，拼起来就是当时检查的同一段话。
    """
    import sqlite3
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    sql = ("select doc_id, group_concat(ifnull(heading,'') || char(10) || ifnull(body_text,'') || char(10) || ifnull(notes_text,''), char(10)) txt from contexts group by doc_id")
    if limit:
        sql += " limit %d" % int(limit)
    changed = 0
    stats = {}
    for r in con.execute(sql).fetchall():
        v = screen_text(r["txt"] or "")
        stats[v.status] = stats.get(v.status, 0) + 1
        con.execute("update documents set sensitive_status=?, sensitive_hits=? where doc_id=?",
                    (v.summary(), json.dumps(v.hits, ensure_ascii=False), r["doc_id"]))
        changed += 1
    con.commit()
    con.close()
    return dict({"scanned": changed}, **stats)