# -*- coding: utf-8 -*-
"""只读入口共用的输出路径保护。

为什么单独成模块：两个 CLI（排程提案、资产目录提案）都要拒绝把 --json
写到输入文件上。复制两份判断，迟早会有一份漏掉硬链接或附属文件——
那种漏法在正常路径上永远测不出来，只有真的覆盖了数据才会发现。

判断必须用**文件身份**而不是字符串路径：
  * `a/../b.json` 与 `b.json` 是同一个文件；
  * 硬链接是两个不同的路径、同一个 inode；
  * SQLite 还会在旁边生成 `-wal`/`-shm`/`-journal`。
只比较规范化的字符串路径，这三种都会漏。
"""
from __future__ import annotations

import os
from typing import Iterable, List, Tuple

#: SQLite 可能创建在同一位置附近的附属文件后缀。
SQLITE_SIDECARS = ("", "-wal", "-shm", "-journal")


def same_file(path: str, protected: str) -> bool:
    """两个路径是否指向同一个**文件实体**。

    先比 realpath（能识别 `..` 与符号链接），再用 `os.path.samefile`
    比 inode（能识别硬链接）。目标不存在时按不同文件处理——
    这时还没有文件可被覆盖。
    """
    if not path or not protected:
        return False
    if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(protected)):
        return True
    try:
        return os.path.samefile(path, protected)
    except FileNotFoundError:
        return False


def protected_variants(path: str) -> List[str]:
    """一个受保护文件的原始路径与真实路径（两者都要参与比对）。"""
    return list(dict.fromkeys((path, os.path.realpath(path)))) if path else []


def find_conflict(out_path: str,
                  protected: Iterable[Tuple[str, str]],
                  ) -> Tuple[str, str]:
    """检查输出路径是否撞上任一受保护文件。

    `protected` 每项是 (标签, 路径)。返回 (标签, 命中的路径)，未命中返回
    ("", "")。

    对每个受保护路径同时检查它的 SQLite 附属文件——只挡主库不挡 `-wal`，
    写入仍会破坏数据库的一致性。
    """
    for label, path in protected:
        if not path:
            continue
        for base in protected_variants(path):
            for suffix in SQLITE_SIDECARS:
                if same_file(out_path, base + suffix):
                    return label, base + suffix
    return "", ""


def guard_output(out_path: str, protected: Iterable[Tuple[str, str]]) -> str:
    """返回错误消息（空串表示通过）。调用方据此返回退出码 2。

    为什么要返回消息而不是抛异常：CLI 要打印一句人能读懂的话并退出 2，
    让调用方一眼看出「不是运行失败，是拒绝覆盖」。
    """
    if not out_path:
        return ""
    try:
        label, hit = find_conflict(out_path, protected)
    except OSError as exc:
        return "cannot verify --json output path: %s" % exc
    if not label:
        return ""
    return ("--json must not point at an input file (%s): %s; "
            "the proposal is read-only and will not overwrite an input"
            % (label, hit))
