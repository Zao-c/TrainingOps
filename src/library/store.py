"""内容寻址对象存储 / Content-addressed blob store.

图片与提取物按 sha256 落盘，天然去重：同一张图出现在 20 份课件里，磁盘上只有一份。
存储位置在 V2 仓库内（assets/real/objects/xx/<sha>.<ext>），**绝不写回源目录**。
"""
from __future__ import annotations

import hashlib
import os
from typing import Optional, Tuple


class ObjectStore:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    def path_for(self, digest: str, ext: str = "") -> str:
        if not ext.startswith("."):
            ext = "." + ext if ext else ""
        return os.path.join(self.root, digest[:2], digest + ext)

    def exists(self, digest: str, ext: str = "") -> bool:
        return os.path.exists(self.path_for(digest, ext))

    def put(self, blob: bytes, ext: str = "") -> Tuple[str, str]:
        digest = hashlib.sha256(blob).hexdigest()
        path = self.path_for(digest, ext)
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(blob)
            os.replace(tmp, path)
        return digest, path

    def size(self, digest: str, ext: str = "") -> int:
        p = self.path_for(digest, ext)
        return os.path.getsize(p) if os.path.exists(p) else 0
