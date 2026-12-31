"""给 goose 调工具用的身份令牌。

开对话时后端给这个人的 goose 会话附上 ``Authorization: Bearer <身份令牌>``，goose 每次调我们的工具都原样带回来；
工具用 ``verify_tool_token`` 认出是谁，再用 ``user_from_tool_token`` 查库拿到 CurrentUser（权限按当下的算）。

令牌里的会话编号（sid）是 **我们自己的对话编号**（``qa_session.id``），不是 goose 那边的会话编号：
开对话时由 ``app/modules/chat`` 发出。工具里要知道「现在在哪条对话里」，用
``app.modules.chat.service.session_for_tool(db, me)``，不要自己拿 sid 去查。

令牌 = base64url(JSON{uid, sid, exp}) + "." + base64url(HMAC-SHA256)。不是登录令牌，不能拿来调普通接口。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import ApiError

if TYPE_CHECKING:
    from app.core.deps import CurrentUser


class ToolTokenError(Exception):
    """身份令牌不对或过期了。"""


@dataclass(frozen=True)
class ToolIdentity:
    user_id: uuid.UUID
    session_id: str          # 对话编号（qa_session.id）
    expires_at: int          # 到期时间（秒）


def _key() -> bytes:
    if settings.tool_token_key:
        return settings.tool_token_key.encode("utf-8")
    return hmac.new(settings.jwt_signing_key.encode("utf-8"), b"rtqen-tool-token", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_tool_token(user: "CurrentUser | uuid.UUID | Any", session_id: str, ttl_minutes: int | None = None) -> str:
    """``user`` 给 CurrentUser、AppUser 或账号编号都行；``session_id`` 是对话编号（qa_session.id）。"""
    user_id = user if isinstance(user, uuid.UUID) else user.id
    minutes = ttl_minutes if ttl_minutes is not None else settings.tool_token_minutes
    payload = {"uid": str(user_id), "sid": str(session_id), "exp": int(time.time() + minutes * 60)}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64(hmac.new(_key(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_tool_token(token: str | None) -> ToolIdentity:
    """核对令牌，返回里面记的人和会话；不对或过期抛 ToolTokenError。前面带着 ``Bearer `` 也认。"""
    token = (token or "").strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    body, sep, sig = token.partition(".")
    if not sep or not body or not sig:
        raise ToolTokenError("身份令牌格式不对")
    expected = _b64(hmac.new(_key(), body.encode("ascii", "ignore"), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, sig):
        raise ToolTokenError("身份令牌不对")
    try:
        payload = json.loads(_unb64(body))
        ident = ToolIdentity(uuid.UUID(payload["uid"]), str(payload["sid"]), int(payload["exp"]))
    except (ValueError, KeyError, TypeError) as e:
        raise ToolTokenError("身份令牌内容不对") from e
    if ident.expires_at < time.time():
        raise ToolTokenError("身份令牌过期了")
    return ident


def user_from_tool_token(db: Session, token: str | None) -> "CurrentUser":
    """工具的第一件事：令牌 → CurrentUser（查库，停用、改角色马上生效）。不过抛 ApiError 401。"""
    from app.core.deps import build_current_user

    try:
        ident = verify_tool_token(token)
    except ToolTokenError as e:
        raise ApiError(401, "TOOL_TOKEN_INVALID", str(e)) from None
    me = build_current_user(db, ident.user_id, check_session=False)
    me.extra["session_id"] = ident.session_id
    # 老名字，留着不改：工具入口和对话那块还按这个键取。里面是对话编号，不是 goose 的会话编号
    me.extra["goose_session_id"] = ident.session_id
    return me
