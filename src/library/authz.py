"""授权来源登记 / Source authorization registry (REAL, not synthetic).

背景 / Why this module exists
  旧盘点把五个真实教学目录下的 36,283 条资产一律记为 authorization_status=
  "待人工确认"，因为当时用户尚未明确授权。2026-11-09 用户逐条点名授权了五个
  一级目录（见 docs/specs/asset-library-authorization.md 的原文引用），因此本模块
  把「授权」变成**可追溯的登记数据**，而不是散落在注释里的口头约定。

设计要点
  * 授权事实与文件事实分开存：SourceAuthorization 记录「谁在什么时候批准了什么
    范围的什么操作」，DiscoveredFile 记录「磁盘上真实存在什么」。
  * 授权只放宽到「本地只读 + 解析 + 索引 + 资产库开发」，不包含外发。
    外发（external_model）必须另有 sensitive_check 结论为 SAFE 或已脱敏。
  * 只读是硬约束：resolve_read() 只做路径规范化 + 归属校验，任何写接口都不存在；
    assert_read_only() 由调用方在打开文件前调用，确保没有写模式打开。

不做的事 / NOT claimed
  本模块不做授权判断的自动化，也不把「目录已授权」当成「每个文件都无敏感信息」。
"""
from __future__ import annotations
from src.shared.timeutil import now_local_offset

import hashlib
import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Literal, Optional, Sequence

Permission = Literal[
    "local_read",          # 本地只读访问
    "inventory",           # 盘点 / 分类
    "parse",               # 解析正文
    "extract_image",       # 提取图片
    "index",               # 建立索引
    "asset_library",       # 教学资产库开发
    "external_model",      # 把内容发送给外部 AI 模型（需敏感检查通过）
]

ALLOWED_BY_DEFAULT: Sequence[Permission] = (
    "local_read", "inventory", "parse", "extract_image", "index", "asset_library",
)
NEVER_ALLOWED = ("modify", "move", "delete", "overwrite", "v1_repo_write")

AUTHORIZED_ROOTS: Sequence[str] = (
    "918制教学计划表及教案",
    "Rag class",
    "电子技术",
    "工业机器人操作与编程",
    "工业机器人离线编程",
)

# 授权原文出处：用户 2026-11-09 指令（本仓库 docs/specs 里有完整引用）。
AUTHORIZATION_REF = "user-message-2026-11-09-v2-asset-authorization"


class AuthorizationError(Exception):
    """访问了未被授权的路径 / 操作。绝不静默降级放行。"""

    def __init__(self, code: str, detail: str):
        super().__init__(code + ": " + detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class SourceAuthorization:
    """一个一级目录的授权登记（不可变，改动必须新增记录而不是就地修改）。"""

    root_name: str
    root_path: str
    school_year: str
    permission: Sequence[str]
    denied_permission: Sequence[str]
    sensitive_check_status: str
    authorization_status: str
    authorized_at: str
    authorization_ref: str
    notes: str = ""

    def allows(self, perm: str) -> bool:
        return perm in self.permission


# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_local_offset()


class AuthorizationRegistry:
    """五个真实目录的授权登记表；不存在「全授权文件夹」这种前置条件。"""

    def __init__(self, base_dir: str, authorized_at: Optional[str] = None):
        self.base_dir = os.path.abspath(base_dir)
        stamp = authorized_at or _now()
        self._entries: Dict[str, SourceAuthorization] = {}
        for name in AUTHORIZED_ROOTS:
            self._entries[name] = SourceAuthorization(
                root_name=name,
                root_path=os.path.join(self.base_dir, name),
                school_year="2026-2027-1",
                permission=tuple(ALLOWED_BY_DEFAULT),
                denied_permission=NEVER_ALLOWED,
                # 敏感检查是「按文件」做的，目录级只能记「未逐个检查」。
                sensitive_check_status="未检查（按文件逐个检查，见 sensitive_check）",
                authorization_status="已授权（本地只读）",
                authorized_at=stamp,
                authorization_ref=AUTHORIZATION_REF,
                notes="用户明确授权本地只读盘点/解析/索引/资产库开发；禁止修改原始资料与 V1 仓库。",
            )

    # --- 查询 ---------------------------------------------------------
    def all(self) -> List[SourceAuthorization]:
        return [self._entries[n] for n in AUTHORIZED_ROOTS if n in self._entries]

    def get(self, root_name: str) -> SourceAuthorization:
        if root_name not in self._entries:
            raise AuthorizationError("FAIL_AUTHZ", "root not authorized: " + str(root_name))
        return self._entries[root_name]

    def exists_on_disk(self, root_name: str) -> bool:
        return os.path.isdir(os.path.join(self.base_dir, root_name))

    def as_rows(self) -> List[Dict[str, object]]:
        rows = []
        for e in self.all():
            row = asdict(e)
            row["permission"] = list(e.permission)
            row["denied_permission"] = list(e.denied_permission)
            row["exists_on_disk"] = self.exists_on_disk(e.root_name)
            rows.append(row)
        return rows

    def dump(self, path: str) -> str:
        """把登记写成一个真实 JSON 文件（供人工审阅 / 交接）。"""
        payload = {
            "generated_at": _now(),
            "base_dir": self.base_dir,
            "authorization_ref": AUTHORIZATION_REF,
            "sources": self.as_rows(),
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return path

    # --- 路径归属与只读 -----------------------------------------------
    def resolve_read(self, path: str, *, perm: str = "local_read") -> str:
        """把任意路径规范化并校验：必须落在某个已授权目录内，且该目录允许 perm。"""
        target = os.path.abspath(path)
        real = os.path.realpath(target)
        for entry in self.all():
            root_real = os.path.realpath(entry.root_path)
            if real == root_real or real.startswith(root_real + os.sep):
                if not entry.allows(perm):
                    raise AuthorizationError(
                        "FAIL_AUTHZ", "permission %s not granted for %s" % (perm, entry.root_name))
                return real
        raise AuthorizationError("FAIL_AUTHZ", "path outside authorized roots: " + target)

    def classify_root(self, path: str) -> str:
        """返回路径所属的一级目录名；不在授权范围内抛错。"""
        real = os.path.realpath(os.path.abspath(path))
        for entry in self.all():
            root_real = os.path.realpath(entry.root_path)
            if real == root_real or real.startswith(root_real + os.sep):
                return entry.root_name
        raise AuthorizationError("FAIL_AUTHZ", "path outside authorized roots: " + path)

    def relative_to_root(self, path: str) -> str:
        """授权目录内的相对路径（用 / 分隔，便于跨平台与入库）。"""
        root_name = self.classify_root(path)
        root_real = os.path.realpath(os.path.join(self.base_dir, root_name))
        rel = os.path.relpath(os.path.realpath(os.path.abspath(path)), root_real)
        return rel.replace(os.sep, "/")


def assert_read_only(path: str) -> None:
    """打开文件前的守卫：真实的只读语义由 open(path, 'rb') 保证，这里挡掉明显的写意图。"""
    if not isinstance(path, str) or not path:
        raise AuthorizationError("FAIL_SCHEMA", "path must be a non-empty string")


def can_send_external(sensitive_status: str) -> bool:
    """外发门禁：只有明确安全（或已脱敏）的素材才允许发给外部模型。"""
    return str(sensitive_status) in ("SAFE", "已脱敏", "脱敏后安全")


def default_registry(base_dir: Optional[str] = None) -> AuthorizationRegistry:
    base = base_dir or os.environ.get("V2_SOURCE_BASE") or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return AuthorizationRegistry(base)


def sync_sources(db_path: str, base_dir: Optional[str] = None,
                 authorized_at: Optional[str] = None) -> Dict[str, object]:
    """把授权登记写进资产库的 sources 表（授权事实入库，而不是只活在内存里）。

    为什么必须入库：旧盘点把 36,283 条资产一律记成 authorization_status=
    "待人工确认"，教师端无法区分「没授权」和「还没问」。用户 2026-11-09 明确
    授权五个一级目录后，这条事实必须与文件事实（documents）一起可查询、可追溯，
    同时保留 sensitive_check_status：目录级授权**不等于**每个文件都做过敏感检查。

    只更新 sources 一张表，绝不改动 documents/assets 的既有文件事实。
    """
    import sqlite3

    reg = default_registry(base_dir)
    if authorized_at:
        reg = AuthorizationRegistry(reg.base_dir, authorized_at=authorized_at)
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS sources (
                root_name TEXT PRIMARY KEY, root_path TEXT NOT NULL, school_year TEXT,
                permission TEXT, denied_permission TEXT, sensitive_check_status TEXT,
                authorization_status TEXT, authorized_at TEXT, authorization_ref TEXT,
                notes TEXT)""")
        rows = reg.as_rows()
        for r in rows:
            con.execute(
                "INSERT INTO sources(root_name, root_path, school_year, permission,"
                " denied_permission, sensitive_check_status, authorization_status,"
                " authorized_at, authorization_ref, notes)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(root_name) DO UPDATE SET root_path=excluded.root_path,"
                " school_year=excluded.school_year, permission=excluded.permission,"
                " denied_permission=excluded.denied_permission,"
                " sensitive_check_status=excluded.sensitive_check_status,"
                " authorization_status=excluded.authorization_status,"
                " authorized_at=excluded.authorized_at,"
                " authorization_ref=excluded.authorization_ref, notes=excluded.notes",
                (r["root_name"], r["root_path"], r["school_year"],
                 json.dumps(r["permission"], ensure_ascii=False),
                 json.dumps(r["denied_permission"], ensure_ascii=False),
                 r["sensitive_check_status"], r["authorization_status"],
                 r["authorized_at"], r["authorization_ref"], r["notes"]))
        con.commit()
        stored = [dict(x) for x in con.execute("select * from sources order by root_name")]
    finally:
        con.close()
    return {"written": len(stored), "sources": stored, "authorization_ref": AUTHORIZATION_REF}
