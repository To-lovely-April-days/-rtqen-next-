"""账号这块的纯规则（不碰数据库）：口令够不够、只开资料夹时留哪些权限、头像地址。

照搬老系统 SignupRules.cs 里的 DriveOnlyMode、PasswordRules 和 Avatars.cs。
"""
from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable
from urllib.parse import urlsplit

from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.accounts.permissions import RoleCodes, UserKind

# 只开资料夹：员工只留上传资料和后台管理这几样
DRIVE_ONLY_KEPT: frozenset[str] = frozenset({
    P.CORPUS_UPLOAD, P.CORPUS_MANAGE, P.KB_MANAGE, P.META_MANAGE,
    P.TEMPLATE_MANAGE, P.USER_MANAGE, P.SYSTEM_CONFIG, P.AUDIT_READ,
    P.PRICE_MANAGE, P.CASE_REVIEW,
})


def drive_only_applies(on: bool, role_code: str, kind: str) -> bool:
    """只开资料夹对这个人生不生效：系统管理员、总部审核人、客户不受影响。"""
    return on and kind == UserKind.EMPLOYEE and role_code not in (RoleCodes.ADMIN, RoleCodes.HQ_REVIEWER)


def drive_only_filter(permissions: Iterable[str]) -> list[str]:
    return [p for p in permissions if p in DRIVE_ONLY_KEPT]


def password_problem(password: str | None, old: str | None, username: str) -> str | None:
    """自己定的口令够不够：有问题返回一句话，没问题返回 None。"""
    p = password or ""
    if len(p) < 8:
        return "新口令至少 8 位"
    if len(p) > 128:
        return "新口令太长了"
    if not any(c.isalpha() for c in p) or not any(c.isdecimal() for c in p):
        return "新口令要有字母也要有数字"
    if p == old:
        return "新口令不能和原来的一样"
    if username.lower() in p.lower():
        return "新口令里不要带账号名"
    return None


# 头像：只认钉钉自己放图片的那几个站（https）
_AVATAR_HOSTS = ("dingtalk.com", "dingtalkcdn.com", "alicdn.com")


def avatar_usable(url: str | None) -> bool:
    if not url or not url.strip():
        return False
    try:
        u = urlsplit(url.strip())
    except ValueError:
        return False
    if u.scheme.lower() != "https" or not u.hostname:
        return False
    host = u.hostname.lower()
    return any(host == h or host.endswith("." + h) for h in _AVATAR_HOSTS)


def avatar_token(user_id: uuid.UUID, url: str | None) -> str | None:
    """头像的编号：账号编号 + 头像地址的指纹（16 位）。没有头像、地址不能用的返回 None。"""
    if not avatar_usable(url):
        return None
    digest = hashlib.sha256(url.strip().encode("utf-8")).hexdigest().upper()[:16]  # type: ignore[union-attr]
    return f"{user_id.hex}-{digest}"


def avatar_path(user_id: uuid.UUID, url: str | None) -> str | None:
    """网页取头像的地址（/api/avatars/编号）；没有头像返回 None，网页显示默认的。"""
    t = avatar_token(user_id, url)
    return "/api/avatars/" + t if t else None
