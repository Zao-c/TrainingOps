# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：查询归一化 / 停用词 / 领域词典（从 retrieval.py 原样平移）。

这一层回答的是「用户这句话里，哪些字符和术语是有检索价值的」——完全不碰
数据库、不碰 SQL、不碰排序。它是整个检索链的最上游。

平移纪律（本轮唯一改动是"位置"，不是"逻辑"）
--------------------------------------------
* 常量（STOPWORD_CHARS / COLLOQUIAL_TEMPLATES / DOMAIN_TERMS …）**逐字符相同**；
* 函数体逐行相同，包括排序、切片、遍历顺序；
* `retrieval.py` 仍然是这些名字的**权威导出点**，因此
  `from src.rag.retrieval import DOMAIN_TERMS` 的行为不变。

为什么常量必须留在 retrieval.py 里有一份**字面量**
------------------------------------------------
静态安全审查（tests/unit/test_gate05_security.py::_domain_terms_aliases）会用
AST **读取 retrieval.py 里 DOMAIN_TERMS 的字面量节点**，逐条比对评测问句，
防止「把题面答案写进词典」。如果 DOMAIN_TERMS 在 retrieval.py 里变成
`DOMAIN_TERMS = _terms.DOMAIN_TERMS` 这种引用，扫描器会直接断言失败
（"DOMAIN_TERMS 必须是字面量 dict 才能被静态审查"）——这是**有意的**
防泄漏闸门，不能绕过。

同理，tests/unit/test_abstain_07.py 会 `monkeypatch.setattr(RET, "NO_ANSWER_MARKERS", ())`，
因此模块内的判定函数**必须**经由常量模块的当前属性取值（见 _bind_terms），
不能把常量在导入时复制成局部快照。

因此本轮的分工是：
  * 本模块持有**逻辑**（normalize_query / find_anchors / quality_score …）；
  * retrieval.py 持有**常量的字面量**，并按调用时注入本模块使用。
"""
from __future__ import annotations

import re
from typing import List, Tuple

CJK = re.compile(r"[\u4e00-\u9fff]+")
ASCII_WORD = re.compile(r"[A-Za-z0-9_./+-]+")


def normalize_query(query: str, *, colloquial_templates, stopword_chars) -> str:
    """口语模板归一 + 疑问/语气字剔除；返回仍可读的中文串（可解释）。"""
    s = str(query or "")
    for tpl in colloquial_templates:
        s = s.replace(tpl, " ")
    cleaned = []
    for ch in s:
        cleaned.append(" " if ch in stopword_chars else ch)
    return re.sub(r"\s+", " ", "".join(cleaned)).strip()


def build_alias_map(domain_terms) -> List[Tuple[str, str]]:
    """由别名反查标准术语（小写 -> 标准术语），最长别名优先匹配。

    与改造前在模块顶部执行的循环**完全一致**：同样的遍历顺序、
    同样的 sort key（-len），因此 _ALIAS_MAP 的顺序逐项相同。
    顺序很重要：find_anchors() 依赖它决定锚点出现顺序。
    """
    alias_map: List[Tuple[str, str]] = []
    for term, aliases in domain_terms.items():
        term_name = term if isinstance(term, str) else term[0]
        for a in aliases:
            alias_map.append((a.lower(), term_name))
    alias_map.sort(key=lambda x: -len(x[0]))
    return alias_map


def find_anchors(query: str, alias_map) -> List[str]:
    """返回查询命中的标准领域术语（去重、按出现顺序），即「锚点」。"""
    low = str(query or "").lower()
    found: List[str] = []
    for alias, term in alias_map:
        if alias in low and term not in found:
            found.append(term)
    return found


def quality_score(token: str, *, stopword_chars, domain_terms,
                  query_clean: str = "") -> float:
    """给一个 bigram / ASCII token 打可解释的质量分（0 = 丢弃）。

    * 含停用字的中文 bigram -> 0（怎么/么处/的编/在本/哪吗…）
    * 单字 CJK -> 0（信息量太低）
    * 纯 ASCII 且长度 < 2 -> 0
    * 出现在领域术语里的 bigram -> 1.5（锚点加成）
    * 其余中文 bigram -> 1.0
    * ASCII 型号/缩写（>= 2）-> 1.2（型号、报警号通常高区分度）
    """
    if not token:
        return 0.0
    if ASCII_WORD.fullmatch(token):
        return 1.2 if len(token) >= 2 else 0.0
    if not CJK.fullmatch(token):
        return 0.0
    if len(token) < 2:
        return 0.0
    if any(ch in stopword_chars for ch in token):
        return 0.0
    for term, _aliases in domain_terms.items():
        name = term if isinstance(term, str) else term[0]
        if token in name:
            return 1.5
    return 1.0


def term_to_phrase(term: str, bigrams) -> str:
    """标准术语 -> FTS5 连续 bigram 短语。

    索引列（heading/body）由 expand_for_fts() 写入，内容是空格分隔的连续
    bigram，因此短语 "基尔 尔霍 霍夫 夫电" 能精确匹配该术语连续出现的位置。
    单字 / ASCII 术语退化为单个 token。
    """
    toks = bigrams(term)
    if not toks:
        return ""
    return '"' + " ".join(t.replace('"', '""') for t in toks) + '"'


def quote_token(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def ascii_tokens(raw: str) -> List[str]:
    """从原句抽取 ASCII / 数字 token（型号、报警号、缩写）。

    这是**通用**机制，不是查表：任何形如 10036 / IRB 2600 / E1024 / 9V
    的串都会被抽出。它们作为独立 OR 支路参与召回，用于保证「真实存在的
    报警号 / 型号」不会被语句里的口语成分稀释掉（例如只问『报警号是多少』
    时原句里没有 10036 字样，但「转数计数器」这个真实术语仍可召回）。
    """
    out: List[str] = []
    for w in ASCII_WORD.findall(str(raw or "")):
        wl = w.lower().strip(".,;:!?()[]")
        if len(wl) >= 2 and wl not in out:
            out.append(wl)
    return out
