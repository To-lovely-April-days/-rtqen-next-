"""原件存在本机磁盘上。键的样子和老系统一样：``2025/09/<32位编号>_原名``，老库里的 file_key 照样找得到。

根目录：``settings.files_root``（配置里有的话）→ 环境变量 ``FILES_ROOT`` → ``./data/files``。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from app.core.config import settings

_CHUNK = 1024 * 1024


class StorageKeyError(ValueError):
    """键跑到存储目录外面去了。"""


def files_root() -> str:
    return getattr(settings, "files_root", None) or os.environ.get("FILES_ROOT") or "./data/files"


class FileStorage:
    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self.root = Path(root or files_root()).resolve()

    def _path(self, key: str) -> Path:
        full = (self.root / key).resolve()
        if full != self.root and self.root not in full.parents:
            raise StorageKeyError("非法存储键")
        return full

    @staticmethod
    def _safe(name: str) -> str:
        parts = [p for p in name.replace("\\", "/").replace("\0", "/").split("/") if p]
        return "_".join(parts) or "file"

    def new_key(self, key_hint: str) -> str:
        now = datetime.now(timezone.utc)
        return f"{now:%Y}/{now:%m}/{uuid.uuid4().hex}_{self._safe(key_hint)}"

    def save(self, content: BinaryIO | bytes, key_hint: str) -> tuple[str, int, str]:
        """存一份新的。返回（键，大小，sha256）。"""
        key = self.new_key(key_hint)
        size, digest = self.save_at(key, content)
        return key, size, digest

    def save_at(self, key: str, content: BinaryIO | bytes) -> tuple[int, str]:
        """存到指定的键，已经有就盖掉。返回（大小，sha256）。"""
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256()
        size = 0
        with open(path, "wb") as out:
            if isinstance(content, (bytes, bytearray)):
                out.write(content)
                sha.update(content)
                size = len(content)
            else:
                while True:
                    block = content.read(_CHUNK)
                    if not block:
                        break
                    out.write(block)
                    sha.update(block)
                    size += len(block)
        return size, sha.hexdigest()

    def copy(self, key: str, key_hint: str) -> str:
        """复制一份，返回新键。"""
        new_key = self.new_key(key_hint)
        dst = self._path(new_key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._path(key), dst)
        return new_key

    def path(self, key: str) -> Path:
        return self._path(key)

    def open(self, key: str) -> BinaryIO:
        return open(self._path(key), "rb")

    def read(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        """删掉；本来就没有也不报错。"""
        path = self._path(key)
        if path.is_file():
            path.unlink()


def get_storage() -> FileStorage:
    """FastAPI 依赖，也可以直接调。每次按当下的配置取根目录（测试里会换）。"""
    return FileStorage()
