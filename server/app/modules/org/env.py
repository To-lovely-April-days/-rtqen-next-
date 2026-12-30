"""这块要的几项部署配置。地基的 settings 里还没有这几项，先从 settings 上取、取不到再读环境变量；
以后地基加上同名的（files_root、dingtalk_app_key、dingtalk_app_secret）这里自动用它的。"""
from __future__ import annotations

import os
from pathlib import Path

from app.core.config import settings


def _get(name: str, default: str = "") -> str:
    v = getattr(settings, name, None)
    if v is None or v == "":
        v = os.environ.get(name.upper(), "")
    return str(v).strip() or default


def files_root() -> Path:
    """存文件的根目录（FILES_ROOT，默认 ./data/files）。头像放在它下面的 avatars/。"""
    return Path(_get("files_root", "./data/files"))


def dingtalk_app_key() -> str:
    return _get("dingtalk_app_key")


def dingtalk_app_secret() -> str:
    return _get("dingtalk_app_secret")
