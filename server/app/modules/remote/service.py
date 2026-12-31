"""桌面客户端的钥匙：导入提前生成好的那一批、登录成功后发一把、收回，以及「通道里哪些地址要拦」。

规矩照老系统（RemoteKeyService）：
- 导入：名字或地址已经有的跳过，不覆盖；文件里有一把写得不对，整个文件都不导；
- 发钥匙：同一个人同一台电脑再来，拿回的还是原来那把；一个账号最多同时登记 3 台，
  满了再在新电脑上登录不拦，最早登记的那台自动被挤掉（收回它的钥匙）；
- 一个账号 24 小时里最多有 5 把钥匙被收回，到了就不再挤（被挤掉的钥匙不能再发给别人，等于用掉一把备用钥匙）；
- 「哪些地址要拦」每个请求都要看一眼，缓存 20 秒；钥匙有改动时立刻清掉。
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core import db as core_db
from app.core.audit import write_audit
from app.core.config import settings
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser
from app.modules.remote.models import RemoteKey

MAX_DEVICES = 3            # 一个账号最多同时在几台电脑上登记
MAX_REVOKED_PER_DAY = 5    # 一个账号 24 小时里最多有几把钥匙被收回（挤掉的、管理员收回的都算）
GATE_SECONDS = 20.0

CONFIG_LAN_URL = "remote.lan_url"
CONFIG_CLIENT_VERSION = "remote.client_version"
CONFIG_CLIENT_NOTE = "remote.client_note"


# ── 通道里哪些地址要拦 ───────────────────────────────────────

@dataclass(frozen=True)
class RemoteGate:
    """doors：门铃钥匙的地址；blocked：没发出去的、收回了的钥匙的地址；
    nets：通道用的网段（地址的前三段加一个点，如 "10.8.0."），来源地址落在里面的就是经中转进来的。"""

    doors: frozenset[str] = frozenset()
    blocked: frozenset[str] = frozenset()
    nets: frozenset[str] = field(default_factory=frozenset)

    def from_tunnel(self, ip: str) -> bool:
        """这个来源地址是不是经中转进来的（不是公司内网直接来的）。"""
        return any(ip.startswith(n) for n in self.nets)


class GateCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gate: RemoteGate | None = None
        self._at = 0.0
        self._engine: Any = None

    def get(self) -> RemoteGate | None:
        with self._lock:
            fresh = time.monotonic() - self._at < GATE_SECONDS
            # 换了数据库（测试里每个用例一个新库）就不认旧的
            return self._gate if self._gate is not None and fresh and self._engine is core_db.get_engine() else None

    def stale(self) -> RemoteGate | None:
        """过期了的那一份（数据库一时问不到时顶一下）。"""
        with self._lock:
            return self._gate if self._engine is core_db.get_engine() else None

    def set(self, gate: RemoteGate) -> None:
        with self._lock:
            self._gate, self._at, self._engine = gate, time.monotonic(), core_db.get_engine()

    def clear(self) -> None:
        with self._lock:
            self._gate = None


gate_cache = GateCache()


def net_of(address: str) -> str:
    """通道的网段：钥匙地址的前三段带上点（10.8.0.5 → "10.8.0."）。"""
    dot = address.rfind(".")
    return address[: dot + 1] if dot > 0 else ""


def load_gate(db: Session) -> RemoteGate:
    hit = gate_cache.get()
    if hit is not None:
        return hit
    rows = db.execute(select(RemoteKey.address, RemoteKey.is_door, RemoteKey.user_id, RemoteKey.revoked_at)).all()
    gate = RemoteGate(
        doors=frozenset(a for a, door, _, _ in rows if door),
        blocked=frozenset(a for a, door, user, revoked in rows if not door and (user is None or revoked is not None)),
        nets=frozenset(n for n in (net_of(a) for a, _, _, _ in rows) if n),
    )
    gate_cache.set(gate)
    return gate


def current_gate() -> RemoteGate:
    """不在请求里时用（中间件）：自己开会话查。"""
    hit = gate_cache.get()
    if hit is not None:
        return hit
    db = core_db.new_session()
    try:
        return load_gate(db)
    finally:
        db.close()


# ── 后台看的 ────────────────────────────────────────────────

def overview(db: Session) -> dict[str, Any]:
    """门铃几把、备用钥匙一共几把、还剩几把没发、发出去的清单。"""
    keys = db.scalars(select(RemoteKey).order_by(RemoteKey.name)).all()
    user_ids = {k.user_id for k in keys if k.user_id is not None}
    users = {u.id: u for u in db.scalars(select(AppUser).where(AppUser.id.in_(user_ids))).all()} if user_ids else {}
    pool = [k for k in keys if not k.is_door]
    shown = [k for k in pool if k.user_id is not None or k.revoked_at is not None]
    # 还在用的排前面，收回的排后面；各自里面新发的在前
    shown.sort(key=lambda k: (k.revoked_at is not None, -(k.issued_at.timestamp() if k.issued_at else 0.0)))
    items = []
    for k in shown:
        u = users.get(k.user_id) if k.user_id is not None else None
        items.append({"id": k.id, "name": k.name, "address": k.address,
                      "username": u.username if u else None, "displayName": u.display_name if u else None,
                      "deviceName": k.device_name, "issuedAt": k.issued_at, "revokedAt": k.revoked_at})
    return {
        "doors": sum(1 for k in keys if k.is_door),
        "total": len(pool),
        "free": sum(1 for k in pool if k.user_id is None and k.revoked_at is None),
        "issued": sum(1 for k in pool if k.user_id is not None and k.revoked_at is None),
        "revoked": sum(1 for k in pool if k.revoked_at is not None),
        "items": items,
    }


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def import_keys(db: Session, me: CurrentUser, doors: list[Any] | None, keys: list[Any] | None) -> dict[str, int]:
    """导入：名字或地址已经有的跳过，不覆盖。"""
    doors, keys = list(doors or []), list(keys or [])
    if not doors and not keys:
        raise ApiError.rule("REMOTE_IMPORT_EMPTY", "这个文件里没有钥匙，是不是选错文件了？")
    existing = db.execute(select(RemoteKey.name, RemoteKey.address)).all()
    names, addresses = {n for n, _ in existing}, {a for _, a in existing}
    now = utcnow()
    added_doors = added_keys = skipped = 0
    rows: list[RemoteKey] = []
    for item, is_door in [(d, True) for d in doors] + [(k, False) for k in keys]:
        if not isinstance(item, dict):
            raise ApiError.rule("REMOTE_IMPORT_BAD", "文件里有一项是空的，没有导入任何东西。是不是选错文件了？")
        name = str(item.get("name") or "").strip()
        address = str(item.get("address") or "").strip()
        conf = item.get("conf")
        if not name or len(name) > 64 or not _is_ip(address):
            raise ApiError.rule("REMOTE_IMPORT_BAD", f"文件里有一把钥匙写得不对（名字「{name}」，地址「{address}」），没有导入任何东西。")
        if not is_door and (not isinstance(conf, str) or "[Interface]" not in conf or "PrivateKey" not in conf):
            raise ApiError.rule("REMOTE_IMPORT_BAD", f"「{name}」缺少配置内容，没有导入任何东西。")
        if name in names or address in addresses:
            skipped += 1
            continue
        names.add(name)
        addresses.add(address)
        rows.append(RemoteKey(id=new_id(), name=name, address=address, is_door=is_door,
                              conf=None if is_door else conf, created_at=now))
        if is_door:
            added_doors += 1
        else:
            added_keys += 1
    db.add_all(rows)
    db.commit()
    gate_cache.clear()
    write_audit("remote.key.import", user=me, detail={"doors": added_doors, "keys": added_keys, "skipped": skipped})
    return {"doors": added_doors, "keys": added_keys, "skipped": skipped}


def revoke(db: Session, me: CurrentUser, key_id: uuid.UUID) -> None:
    key = db.get(RemoteKey, key_id)
    if key is None:
        raise ApiError.rule("REMOTE_KEY_NOT_FOUND", "没找到这把钥匙")
    if key.is_door:
        raise ApiError.rule("REMOTE_KEY_IS_DOOR", "门铃钥匙是所有客户端共用的，不能在这里收回")
    if key.revoked_at is None:
        key.revoked_at = utcnow()
    detail = {"name": key.name, "address": key.address, "holder": str(key.user_id) if key.user_id else None,
              "deviceName": key.device_name}
    db.commit()
    gate_cache.clear()
    write_audit("remote.key.revoke", user=me, target_type="remote_key", target_id=key_id, detail=detail)


# ── 发钥匙 ──────────────────────────────────────────────────

def issue(db: Session, user_id: uuid.UUID, username: str, device_id: str, device_name: str | None,
          ip: str | None) -> str:
    """给这个人的这台电脑发一把钥匙，返回配置原文。"""
    device_id = (device_id or "").strip()
    if not device_id or len(device_id) > 64:
        raise ApiError.rule("REMOTE_BAD_DEVICE", "客户端没有报上电脑的编号，请更新客户端后再试")
    if device_name is not None and len(device_name) > 80:
        device_name = device_name[:80]

    mine = db.scalars(select(RemoteKey).where(
        RemoteKey.is_door.is_(False), RemoteKey.user_id == user_id, RemoteKey.revoked_at.is_(None))).all()
    for k in mine:
        if k.device_id == device_id and k.conf:
            conf = k.conf
            db.rollback()
            return conf
    # 登记满了：这次登录会把最早登记的那台挤掉。先看这一天里已经收回了几把，太多就不再挤
    if len(mine) >= MAX_DEVICES:
        since = utcnow() - timedelta(days=1)
        recent = db.scalar(select(func.count()).select_from(RemoteKey).where(
            RemoteKey.is_door.is_(False), RemoteKey.user_id == user_id,
            RemoteKey.revoked_at.is_not(None), RemoteKey.revoked_at > since)) or 0
        if recent >= MAX_REVOKED_PER_DAY:
            db.rollback()
            raise ApiError.rule(
                "REMOTE_TOO_MANY_SWITCHES",
                f"这个账号一天之内已经换了 {recent} 次电脑，暂时不能再在新电脑上登录。"
                "请先在已经登记的电脑上用，明天再试；着急的话请联系管理员收回一台不用的。")

    # 两个人同时来领：谁先把「还没人领」的那一行改成自己的谁拿走，另一个换下一把再试
    for _ in range(5):
        free = db.scalars(select(RemoteKey).where(
            RemoteKey.is_door.is_(False), RemoteKey.user_id.is_(None), RemoteKey.revoked_at.is_(None),
            RemoteKey.conf.is_not(None)).order_by(RemoteKey.name).limit(1)).first()
        if free is None:
            db.rollback()
            raise ApiError.rule("REMOTE_NO_KEYS", "备用钥匙发完了，请联系管理员再准备一批。")
        free_id, name, address, conf = free.id, free.name, free.address, free.conf or ""
        written = db.execute(
            update(RemoteKey)
            .where(RemoteKey.id == free_id, RemoteKey.user_id.is_(None), RemoteKey.revoked_at.is_(None))
            .values(user_id=user_id, device_id=device_id, device_name=device_name, issued_at=utcnow())
            .execution_options(synchronize_session=False)).rowcount
        db.commit()
        if written != 1:
            continue
        # 先领到新钥匙、再挤旧的：备用钥匙发完了的话上面已经报错，不会白白挤掉一台
        evicted = _evict_oldest(db, user_id, username, free_id, ip)
        gate_cache.clear()
        write_audit("remote.key.issue", user_id=user_id, username=username, target_type="remote_key",
                    target_id=free_id, ip=ip,
                    detail={"name": name, "address": address, "deviceId": device_id, "deviceName": device_name,
                            "evicted": evicted})
        return conf
    raise ApiError.rule("REMOTE_BUSY", "同时登录的人太多，请再点一次登录")


def _evict_oldest(db: Session, user_id: uuid.UUID, username: str, keep: uuid.UUID, ip: str | None) -> list[str]:
    """这个账号手里的钥匙超过 MAX_DEVICES 把时，从最早登记的开始收回，直到不超；刚发的那一把（keep）不动。

    钥匙上没记「最后一次用是什么时候」，所以按登记的先后挤。被挤掉的那台下次打开会回到登录页，重新登录就能接着用。
    返回被挤掉的电脑名（记进日志）。
    """
    others = db.execute(select(RemoteKey.id, RemoteKey.name, RemoteKey.address, RemoteKey.device_id,
                               RemoteKey.device_name).where(
        RemoteKey.is_door.is_(False), RemoteKey.user_id == user_id, RemoteKey.revoked_at.is_(None),
        RemoteKey.id != keep).order_by(RemoteKey.issued_at, RemoteKey.name)).all()
    db.commit()
    names: list[str] = []
    for old in others[: max(0, len(others) + 1 - MAX_DEVICES)]:
        # 同一个账号两台新电脑同时登录：谁先把这一行改成「收回」谁算数，另一个不重复记
        done = db.execute(update(RemoteKey).where(RemoteKey.id == old.id, RemoteKey.revoked_at.is_(None))
                          .values(revoked_at=utcnow()).execution_options(synchronize_session=False)).rowcount
        db.commit()
        if done != 1:
            continue
        names.append(old.device_name or old.name)
        write_audit("remote.key.evict", user_id=user_id, username=username, target_type="remote_key",
                    target_id=old.id, ip=ip,
                    detail={"name": old.name, "address": old.address, "deviceId": old.device_id,
                            "deviceName": old.device_name})
    return names


# ── 在公司里直连内网：对暗号 ─────────────────────────────────

def lan_key(user_id: uuid.UUID) -> bytes:
    """这个账号的暗号：由服务器自己的登录密钥和账号编号算出来，不用存。

    算法和老系统一模一样（HMAC-SHA256，密钥是 JWT_SIGNING_KEY 的字节，内容是 "rtqen-lan:" 加带连字符的小写账号编号），
    所以登录密钥沿用老系统那一个的话，已经发出去的客户端不用换。"""
    return hmac.new(settings.jwt_signing_key.encode("utf-8"), f"rtqen-lan:{user_id}".encode("utf-8"),
                    hashlib.sha256).digest()


def lan_proof(user_id: uuid.UUID, nonce: str) -> str:
    return hmac.new(lan_key(user_id), nonce.encode("utf-8"), hashlib.sha256).hexdigest()
