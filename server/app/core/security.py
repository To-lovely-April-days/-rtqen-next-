"""登录令牌（JWT）和口令哈希。

- JWT：HS256，声明 sub / name / role / company / sid，另带 iss、aud、exp；核对时时钟允许差 30 秒。
- 口令：PBKDF2-SHA256，格式 ``pbkdf2$迭代数$盐(base64)$哈希(base64)``，和老系统
  Pbkdf2PasswordHasher.cs 完全一样（21 万次、盐 16 字节、哈希 32 字节），老库的口令直接能认。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt

from app.core.config import settings

LEEWAY_SECONDS = 30
SALT_SIZE = 16
HASH_SIZE = 32


class TokenError(Exception):
    """令牌不对或过期了。"""


def issue_jwt(user_id: uuid.UUID, username: str, role_code: str, company_id: uuid.UUID,
              session_id: uuid.UUID, lifetime_minutes: int | None = None) -> str:
    minutes = lifetime_minutes if lifetime_minutes and lifetime_minutes > 0 else settings.jwt_lifetime_minutes
    payload = {
        "sub": str(user_id),
        "name": username,
        "role": role_code,
        "company": str(company_id),
        # 互斥会话标识：和 app_user.active_session_id 比，不一样就是被顶下线了
        "sid": str(session_id),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=minutes),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
    }
    return jwt.encode(payload, settings.jwt_signing_key, algorithm="HS256")


def decode_jwt(token: str) -> dict[str, Any]:
    """核对并拆开令牌；不对、过期都抛 TokenError。"""
    try:
        return jwt.decode(
            token, settings.jwt_signing_key, algorithms=["HS256"],
            issuer=settings.jwt_issuer, audience=settings.jwt_audience,
            leeway=LEEWAY_SECONDS, options={"require": ["exp", "sub", "sid"]},
        )
    except jwt.PyJWTError as e:
        raise TokenError(str(e)) from e


def hash_password(password: str) -> str:
    iterations = settings.password_iterations
    salt = os.urandom(SALT_SIZE)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, HASH_SIZE)
    return f"pbkdf2${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str | None) -> bool:
    parts = (stored or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2":
        return False
    try:
        iterations = int(parts[1])
        salt = base64.b64decode(parts[2], validate=True)
        expected = base64.b64decode(parts[3], validate=True)
    except (ValueError, binascii.Error):
        return False
    if iterations <= 0 or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, iterations, len(expected))
    return hmac.compare_digest(actual, expected)
