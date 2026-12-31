"""这块要的几项部署配置：都从地基的 settings 取（server/.env 里写的也认）。"""
from __future__ import annotations

from pathlib import Path

from app.core.config import settings


def files_root() -> Path:
    """存文件的根目录（FILES_ROOT，默认 ./data/files）。头像放在它下面的 avatars/。"""
    return settings.files_dir


def dingtalk_app_key() -> str:
    return settings.dingtalk_app_key.strip()


def dingtalk_app_secret() -> str:
    return settings.dingtalk_app_secret.strip()
