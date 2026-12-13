# -*- coding: utf-8 -*-
"""知识点可见性验收契约（RAG-TRUST-RELEASE-07 建立，供新旧验收脚本共用）。

历史脚本写死了两种**过时**断言：
  * `accept_rag_authz_03.py`：要求「两班知识点集合不同」且「两班知识点都非空」；
  * `accept_rag_quality_04.py`：要求「两班知识点均为空」。

两者在 Round 17 之后都不再成立：人工审核产生了 3 条 VERIFIED 来源行（RobotStudio /
ROB-OFL），C1 可见、C2 不可见。于是旧断言一边要求非空、一边要求为空，**口径互相矛盾**，
任何一次真实运行都必然有一个脚本失败。这不是权限退化，是断言过时。

本模块给出**唯一**的现行口径，逐条可测：

  K1  只显示 review_status == 'VERIFIED' 且来源文档授权有效（scope.admits_doc）的知识点；
  K2  每条显示出来的知识点必须能回查到可信文档（documents.doc_id 存在）与对应
      unit_index（非空且 >= 0），即 provenance 可追溯；
  K3  不能跨班级泄露：C1 的可见集合与 C2 的可见集合中，任何一条都不得来自对方
      独占（对方可见、己方不可见）的来源文档；
  K4  **0 条知识点是合法的安全状态**：空集不得被判为失败，也不得反过来强制非空。

这里刻意不写任何具体 doc_id / point 文本：契约只描述结构性质，具体数据由库决定。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional

KP_SOURCE_VERIFIED = "VERIFIED"


def _rows(con: sqlite3.Connection, sql: str, params: tuple) -> List[Dict[str, Any]]:
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def verified_kp_with_provenance(db_path: str, limit: int = 200) -> List[Dict[str, Any]]:
    """全库 VERIFIED 来源行 + 文档回查（不做 scope 过滤，供验收脚本自行裁剪）。

    返回字段：asset_id / point / doc_id / unit_index / review_status / evidence /
              doc_exists / doc_course_code / doc_rel_path
    """
    con = sqlite3.connect(db_path)
    try:
        return _rows(con,
                     "select s.asset_id, s.point, s.doc_id, s.unit_index,"
                     "       s.review_status, s.evidence,"
                     "       d.doc_id is not null as doc_exists,"
                     "       d.course_code as doc_course_code,"
                     "       d.rel_path as doc_rel_path"
                     "  from knowledge_point_sources s"
                     "  left join documents d on d.doc_id = s.doc_id"
                     " where s.review_status = ?"
                     " order by s.point, s.doc_id, s.unit_index"
                     " limit ?",
                     (KP_SOURCE_VERIFIED, int(limit)))
    finally:
        con.close()


def check_kp_contract(rows: List[Dict[str, Any]], *,
                      scope: Optional[Any] = None,
                      label: str = "") -> Dict[str, Any]:
    """按 K1/K2/K4 检查一批**已返回给调用方**的知识点行。

    rows 需要包含 doc_id / unit_index / review_status（缺字段按违规计）。
    scope 传入时额外做 K1 的授权有效性检查（scope.admits_doc）。
    返回 {"ok": bool, "violations": [...], "n": int, "n_empty_ok": bool}
    """
    violations: List[str] = []
    for i, r in enumerate(rows):
        doc_id = r.get("doc_id")
        unit_index = r.get("unit_index")
        status = r.get("review_status")
        if status != KP_SOURCE_VERIFIED:
            violations.append("%s[%d] review_status=%r != VERIFIED" % (label, i, status))
        if not doc_id:
            violations.append("%s[%d] doc_id 为空，无法回查文档" % (label, i))
        else:
            cc = r.get("doc_course_code")
            if scope is not None and not scope.admits_doc(doc_id, cc):
                violations.append("%s[%d] doc_id=%s 不在授权范围内" % (label, i, doc_id))
        if unit_index is None or int(unit_index) < 0:
            violations.append("%s[%d] unit_index=%r 无法回查对应单元" % (label, i, unit_index))
        if r.get("doc_exists") is False:
            violations.append("%s[%d] doc_id=%s 在 documents 表不存在" % (label, i, doc_id))
    return {"ok": not violations, "violations": violations,
            "n": len(rows), "n_empty_ok": len(rows) == 0}


def cross_class_leak(a_rows: List[Dict[str, Any]], b_rows: List[Dict[str, Any]],
                     a_scope: Any, b_scope: Any) -> List[str]:
    """K3：A 能看到、但 B 的 scope 不允许的 doc_id，若出现在 B 的返回里即为泄露。

    注意：MaterialScope.admits_doc 的 course_code 参数**不是可选的语义**——整课程
    授权只体现在 course_codes 上，只传 doc_id 会把合法可见的文档误判为不可见。
    因此这里必须把来源行的 doc_course_code 一起传进去。
    """
    leaks: List[str] = []
    for r in b_rows:
        doc_id = r.get("doc_id")
        cc = r.get("doc_course_code")
        if doc_id and a_scope.admits_doc(doc_id, cc) and not b_scope.admits_doc(doc_id, cc):
            leaks.append("B 返回了 A 独占文档 %s" % doc_id)
    for r in a_rows:
        doc_id = r.get("doc_id")
        cc = r.get("doc_course_code")
        if doc_id and b_scope.admits_doc(doc_id, cc) and not a_scope.admits_doc(doc_id, cc):
            leaks.append("A 返回了 B 独占文档 %s" % doc_id)
    return leaks


__all__ = ["KP_SOURCE_VERIFIED", "verified_kp_with_provenance",
           "check_kp_contract", "cross_class_leak"]
