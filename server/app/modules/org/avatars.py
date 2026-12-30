"""头像的纯规则：哪些地址能用、取头像的编号怎么算和怎么认、下载来的是不是图片。照搬老系统 Avatars.cs。

从钉钉同步来的是一个图片地址。服务器第一次用到时下载存一份，网页从自己服务器取，不直接连钉钉。
取头像的地址里带着「谁 + 头像地址的指纹」：头像在钉钉里换了，地址就跟着变，旧图自然不再用。
"""
from __future__ import annotations

import uuid

from app.modules.accounts.rules import avatar_path, avatar_token, avatar_usable  # noqa: F401  （地址和编号的算法在账号那块）

MAX_BYTES = 2 * 1024 * 1024   # 单张头像最大多少字节（超过的不存）
_HEX = frozenset("0123456789abcdefABCDEF")


def storage_key(token: str) -> str:
    """缓存的图片存在哪（相对文件根目录）。"""
    return "avatars/" + token


def try_user(token: str | None) -> uuid.UUID | None:
    """从编号里取出是谁的头像。编号写得不对（不是 32 位账号编号 + 横线 + 16 位指纹）返回 None。"""
    if token is None or len(token) != 49 or token[32] != "-":
        return None
    if not all(c in _HEX for c in token[33:]) or not all(c in _HEX for c in token[:32]):
        return None
    try:
        return uuid.UUID(hex=token[:32])
    except ValueError:
        return None


def image_type(head: bytes) -> str | None:
    """看文件开头认图片类型（jpg、png、gif、webp）；不是图片返回 None。下载来的东西先过这一关才存。"""
    if len(head) >= 3 and head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(head) >= 8 and head[:4] == b"\x89PNG":
        return "image/png"
    if len(head) >= 6 and head[:4] == b"GIF8":
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None
