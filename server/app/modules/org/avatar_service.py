"""头像的缓存。照搬老系统 AvatarService.cs。

钉钉同步只记下头像地址，这里在第一次有人要看时去下载、存一份（FILES_ROOT/avatars/编号），以后直接给存着的。
头像在钉钉里换了，同步后地址变、编号跟着变，新的再下载一次，旧的那份在同步时删掉。
下载不下来的（钉钉那边删了、服务器这会儿连不上）过十分钟再试，这期间网页显示默认头像。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.accounts.models import AppUser
from app.modules.org import avatars, env
from app.tools import outbound

log = logging.getLogger("rtqen.org.avatars")

RETRY_AFTER_SECONDS = 600
_failed: dict[str, float] = {}       # 下载没成的：编号 → 什么时候可以再试
_lock = threading.Lock()

# 测试时换成假的：set_transport(httpx.MockTransport(...))
_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = transport
    _failed.clear()


def _path(token: str) -> Path:
    # 编号已经过 try_user 核对（只有十六进制和一个横线），不会跑出 avatars 目录
    return env.files_root() / "avatars" / token


def get(db: Session, token: str) -> tuple[bytes, str] | None:
    """取头像图片：(内容, 类型)。编号不对、这个人现在的头像已经不是这一张、下载不下来，都返回 None。"""
    user_id = avatars.try_user(token)
    if user_id is None:
        return None
    url = db.scalar(select(AppUser.avatar_url).where(AppUser.id == user_id))
    # 编号里的指纹要和这个人现在的头像地址对得上：换过头像的旧编号不再给
    if not avatars.avatar_usable(url) or avatars.avatar_token(user_id, url) != token:
        return None

    path = _path(token)
    if path.is_file():
        data = path.read_bytes()
        kind = avatars.image_type(data)
        if kind is not None:
            return data, kind
        path.unlink(missing_ok=True)   # 存坏了的：删掉重新下载

    until = _failed.get(token)
    if until is not None and until > time.time():
        return None
    data = _download(url.strip())  # type: ignore[union-attr]
    kind = avatars.image_type(data) if data is not None else None
    if data is None or kind is None:
        _failed[token] = time.time() + RETRY_AFTER_SECONDS
        return None
    _failed.pop(token, None)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return data, kind


def delete(token: str) -> None:
    """删掉存着的旧头像（同步时头像换了、清了）。"""
    if avatars.try_user(token) is None:
        return
    try:
        _path(token).unlink(missing_ok=True)
    except OSError:
        log.warning("旧头像没删掉：%s", token)


def _download(url: str) -> bytes | None:
    """把图片下载下来（最多 avatars.MAX_BYTES）。连不上、不是 200、太大，都返回 None。只连公网，不跟着跳转走（免得被带到别的站）。"""
    try:
        with httpx.Client(transport=_transport or outbound.PublicTransport(), timeout=15, follow_redirects=False,
                          trust_env=False) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code < 200 or resp.status_code >= 300:
                    return None
                length = resp.headers.get("Content-Length")
                if length is not None and length.isdigit() and int(length) > avatars.MAX_BYTES:
                    return None
                buf = bytearray()
                for chunk in resp.iter_bytes(16 * 1024):
                    if len(buf) + len(chunk) > avatars.MAX_BYTES:
                        return None
                    buf.extend(chunk)
                return bytes(buf)
    except (httpx.HTTPError, OSError) as e:
        log.warning("头像没下载下来：%s（%s）", url, type(e).__name__)
        return None
