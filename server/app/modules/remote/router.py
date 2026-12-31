"""桌面客户端的接口。

客户端（../htagentpt/client，Go 写的）用到的：
- ``POST /api/remote/enroll``    登录换钥匙（经门铃钥匙的通道来）
- ``GET  /api/remote/lan``       登录后问：内网地址是什么、我的暗号是什么
- ``POST /api/remote/lan-proof`` 对暗号：证明自己是公司服务器（只答从内网直接来的）
- 所有请求：钥匙被收回时回 403，带响应头 ``X-Rtqen-Key: revoked``（gate.py）

网页用到的：
- ``GET /api/remote/client``                 客户端最新是哪一版（登录了都能读）
- ``/api/ops/remote-keys`` 一组             后台「备份与远程接入」里管钥匙（要 system.config）
"""
from __future__ import annotations

import ipaddress
import json
import uuid
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, client_ip, current_user, require_permission
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.accounts import service as accounts
from app.modules.accounts.permissions import PermissionKeys
from app.modules.remote import service
from app.modules.remote.throttle import throttle

remote_router = APIRouter(prefix="/api/remote", tags=["remote"])
keys_router = APIRouter(prefix="/api/ops/remote-keys", tags=["remote"])
routers = [remote_router, keys_router]

IMPORT_MAX_BYTES = 2 * 1024 * 1024


def _real_ip(request: Request) -> str:
    """来访地址：uvicorn 核过的那个（只信 FORWARDED_ALLOW_IPS 里的 nginx 传来的 X-Forwarded-For）。

    不看 ``X-Real-IP``：谁直接连到后端都能自己写一个。跑代码的容器就能这样冒充内网电脑来骗暗号。
    """
    ip = (client_ip(request) or "").strip()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return ""               # 认不出地址的，当不知道从哪来
    return ip


def _header_disagrees(request: Request, ip: str) -> bool:
    """带了 ``X-Real-IP``、但和核过的地址对不上：要么是冒充的，要么是 FORWARDED_ALLOW_IPS 没配对
    （后端看到的是 nginx 自己的地址，分不清请求是不是经中转来的）。两种都不能当成「从内网直接来的」。"""
    header = (request.headers.get("X-Real-IP") or "").strip()
    return bool(header) and header != ip


def _bad(code: str, message: str, status: int = 400) -> ApiError:
    return ApiError(status, code, message)


# ── 登录换钥匙 ──────────────────────────────────────────────

class EnrollBody(CamelModel):
    username: str | None = None
    password: str | None = None
    terminal_id: str | None = None
    terminal_name: str | None = None
    device_id: str | None = None
    device_name: str | None = None


@remote_router.post("/enroll")
def enroll(body: EnrollBody, request: Request, db: Session = Depends(get_db)):
    """匿名。客户端里带着一把人人相同的门铃钥匙，只够得着这一个入口；
    账号口令对了，就发一把只属于这个人这台电脑的钥匙，客户端换上它再进系统。"""
    # 只认从门铃钥匙的通道地址来的：服务器要是看不到通道地址（前面的转发没把地址带过来），门铃的限制就不起作用，这里宁可不发钥匙
    ip = _real_ip(request)
    if not ip or ip not in service.load_gate(db).doors:
        raise ApiError(403, "NOT_FROM_CLIENT", "这个入口只给 RTQEN 客户端第一次登录时用")
    db.rollback()

    username = (body.username or "").strip()
    if not username or not body.password:
        raise _bad("BAD_REQUEST", "账号和口令都要填")

    wait = throttle.minutes_to_wait(username)
    if wait > 0:
        raise ApiError(429, "TOO_MANY_ATTEMPTS", f"口令输错的次数太多了，请 {wait} 分钟后再试")

    terminal_id = body.terminal_id or request.headers.get("X-Terminal-Id") or "unknown"
    try:
        result = accounts.login(db, username, body.password, terminal_id, body.terminal_name, ip)
    except ApiError as e:
        if e.status == 401 and e.code == "BAD_CREDENTIALS":
            throttle.fail(username)
        raise

    profile = result["profile"]
    conf = service.issue(db, uuid.UUID(str(profile["id"])), profile["username"], body.device_id or "",
                         body.device_name, ip)
    return {"token": result["token"], "profile": profile, "supersededOther": result["supersededOther"], "conf": conf}


# ── 在公司里直连内网 ────────────────────────────────────────
# 客户端在外面走中转（慢）；人在公司时同步资料夹可以直接连内网的这台服务器。难处是客户端怎么知道内网里那个地址上的
# 真是公司服务器（在外面的网络里，可能恰好有别的电脑用着同一个内网地址），不能把登录状态交给认错的机器。办法是对暗号：
# 客户端登录后经中转来问（中转这条路是加密的、认得准的），拿到内网地址和一个只属于这个账号的暗号；
# 再去连内网地址，出一道题（一串随机数），对方用暗号算出答案才算数。暗号本身不在内网上传。

@remote_router.get("/lan")
def lan(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """登录后问：内网地址是什么、我的暗号是什么。没填内网地址时 urls 是空的，客户端就一直走中转。"""
    url = runtime_config.get_str(db, service.CONFIG_LAN_URL, "").strip()
    return {"urls": [url] if url else [], "uid": str(me.id), "key": service.lan_key(me.id).hex()}


@remote_router.get("/client")
def client_version(_: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """登录后问：客户端最新是哪一版、去哪拿新版（管理员在后台填的）。后台没填就是空的，网页不提醒。"""
    return {"version": runtime_config.get_str(db, service.CONFIG_CLIENT_VERSION, "").strip(),
            "note": runtime_config.get_str(db, service.CONFIG_CLIENT_NOTE, "").strip()}


class LanProofBody(CamelModel):
    uid: str | None = None
    nonce: str | None = None


_HEX = set("0123456789abcdefABCDEF")


@remote_router.post("/lan-proof")
def lan_proof(body: LanProofBody, request: Request, db: Session = Depends(get_db)):
    """答题：证明自己是公司服务器。不用登录（客户端要先确认是真服务器，才肯把登录状态交出来）。

    只答从内网直接来的；经中转进来的一律不答。不然有人可以在外面的网络里冒充公司服务器的内网地址，
    把收到的题经自己的通道转给真服务器来答，再把答案转回去。
    """
    ip = _real_ip(request)
    g = service.load_gate(db)
    # 没导入过钥匙的节点不答：没有钥匙就没有客户端，用不着答题；而且它不知道通道是哪个网段，分不清请求是不是经中转来的
    if not ip or not g.nets or g.from_tunnel(ip) or _header_disagrees(request, ip):
        raise ApiError(403, "NOT_ON_LAN", "只答从公司内网直接来的")
    nonce = body.nonce or ""
    try:
        uid = uuid.UUID((body.uid or "").strip())
    except ValueError:
        raise _bad("BAD_REQUEST", "题目不对") from None
    if not 32 <= len(nonce) <= 128 or not set(nonce) <= _HEX:
        raise _bad("BAD_REQUEST", "题目不对")
    return {"proof": service.lan_proof(uid, nonce)}


# ── 后台管钥匙 ──────────────────────────────────────────────

_config = require_permission(PermissionKeys.SYSTEM_CONFIG)


@keys_router.get("/lan")
def get_lan(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    """公司服务器在内网的地址（客户端在公司里直连用）。"""
    return {"url": runtime_config.get_str(db, service.CONFIG_LAN_URL, "").strip()}


class LanBody(CamelModel):
    url: str | None = None


def normalize_lan_url(raw: str | None) -> str:
    """只收 http://主机:端口 这个样子（不带后面的路径）；空的就是不直连。不对抛 BAD_LAN_URL。"""
    url = (raw or "").strip().rstrip("/")
    if not url:
        return ""
    bad = _bad("BAD_LAN_URL", "地址要写成 http://192.168.1.20:8080 这个样子：http 开头，后面是内网地址和端口，不带别的")
    if len(url) > 200:
        raise bad
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        raise bad from None
    host = (u.hostname or "").lower()
    if u.scheme.lower() != "http" or not host or u.path not in ("", "/") or u.query or u.fragment \
            or u.username is not None or u.password is not None or "@" in u.netloc:
        raise bad
    loopback = host == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if loopback:
        raise bad
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}" + (f":{port}" if port not in (None, 80) else "")


@keys_router.put("/lan")
def set_lan(body: LanBody, me: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    url = normalize_lan_url(body.url)
    runtime_config.set_value(db, service.CONFIG_LAN_URL, url, me.id)
    db.commit()
    write_audit("remote.lan_url", user=me, detail={"url": url})
    return {"url": url}


class ClientBody(CamelModel):
    version: str | None = None
    note: str | None = None


@keys_router.put("/client")
def set_client(body: ClientBody, me: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    """填客户端最新的版本号和「去哪拿新版」那句话。
    版本号只收 2026.12.28 这个样子：两到四段数字，用点隔开；空的就是不提醒。"""
    version = (body.version or "").strip()
    note = (body.note or "").strip()
    if version:
        parts = version.split(".")
        ok = 2 <= len(parts) <= 4 and all(1 <= len(p) <= 4 and all("0" <= c <= "9" for c in p) for p in parts)
        if not ok:
            raise _bad("BAD_CLIENT_VERSION", "版本号要写成 2026.12.28 这个样子（客户端「关于」里显示的那个）")
    if len(note) > 200:
        raise _bad("BAD_CLIENT_NOTE", "「去哪拿新版」那句话写短一点，200 个字以内")
    runtime_config.set_value(db, service.CONFIG_CLIENT_VERSION, version, me.id)
    runtime_config.set_value(db, service.CONFIG_CLIENT_NOTE, note, me.id)
    db.commit()
    write_audit("remote.client_version", user=me, detail={"version": version, "note": note})
    return {"version": version, "note": note}


@keys_router.get("")
def overview(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return service.overview(db)


@keys_router.post("/import")
async def import_keys(request: Request, me: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    """导入云服务器上生成好的那个文件（rtqen-keys-import.json）：``{"doors": [...], "keys": [...]}``，
    每项是 ``{"name", "address", "conf"}``。最大 2 MB。"""
    raw = await request.body()
    if len(raw) > IMPORT_MAX_BYTES:
        raise ApiError(413, "TOO_LARGE", "这个文件太大了，钥匙文件不会超过 2 MB，是不是选错文件了？")
    try:
        data: Any = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise _bad("BAD_REQUEST", "这不是钥匙文件（要选 rtqen-keys-import.json）") from None
    if not isinstance(data, dict):
        raise _bad("BAD_REQUEST", "这不是钥匙文件（要选 rtqen-keys-import.json）")
    doors, keys = data.get("doors"), data.get("keys")
    if (doors is not None and not isinstance(doors, list)) or (keys is not None and not isinstance(keys, list)):
        raise _bad("BAD_REQUEST", "这不是钥匙文件（要选 rtqen-keys-import.json）")
    return await run_in_threadpool(service.import_keys, db, me, doors, keys)


@keys_router.post("/{key_id}/revoke", status_code=204)
def revoke(key_id: uuid.UUID, me: CurrentUser = Depends(_config), db: Session = Depends(get_db)) -> Response:
    service.revoke(db, me, key_id)
    return Response(status_code=204)
