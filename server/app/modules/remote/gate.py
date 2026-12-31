"""桌面客户端的通道把关（老系统的 RemoteGateMiddleware）。

经云服务器中转进来的请求，来源地址就是那把钥匙在通道里的地址（中转保证了每把钥匙只能用自己的地址；
前面的 nginx 传给后端，uvicorn 只信 FORWARDED_ALLOW_IPS 里的 nginx，核过后放在 ``scope["client"]``）。按这个地址拦两种：
门铃钥匙（编在客户端里、人人相同）只能碰「登录换钥匙」这一个入口；没发出去的、已经收回的钥匙什么都碰不了。
WebSocket 也照这两条拦（门铃钥匙没有 WebSocket 可用）。
不是从通道来的请求（公司内网）地址对不上任何一把钥匙，不受影响。

``X-Real-IP`` 这个头谁都能自己写，所以它只能让拦得更多，不能让拦得更少：它写的地址要拦，也照拦
（FORWARDED_ALLOW_IPS 没配对、核过的地址是 nginx 自己的时，收回的钥匙靠它还拦得住）。

写成纯 ASGI 的中间件，由这块的 ``middleware.py`` 在建应用时 ``app.add_middleware(RemoteGateMiddleware)`` 加上
（``app/main.py`` 收各包的 ``middleware.py``）。
"""
from __future__ import annotations

import ipaddress
import json
import logging

import anyio

from app.modules.remote import service

log = logging.getLogger("rtqen.remote.gate")

ENROLL_PATH = "/api/remote/enroll"


def _json(status: int, code: str, message: str, extra: list[tuple[bytes, bytes]] | None = None):  # noqa: ANN202
    body = json.dumps({"code": code, "message": message}, ensure_ascii=False).encode("utf-8")
    start = {"type": "http.response.start", "status": status,
             "headers": [(b"content-type", b"application/json; charset=utf-8"),
                         (b"content-length", str(len(body)).encode()), *(extra or [])]}
    return start, {"type": "http.response.body", "body": body}


def _could_be_tunnel(ip: str) -> bool:
    """本机自己来的（健康检查）、认不出的都不可能是通道地址，不用为它们去查库。"""
    try:
        return not ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


class RemoteGateMiddleware:
    def __init__(self, app) -> None:  # noqa: ANN001
        self.app = app

    @staticmethod
    async def _gate() -> service.RemoteGate | None:
        hit = service.gate_cache.get()
        if hit is not None:
            return hit
        try:
            return await anyio.to_thread.run_sync(service.current_gate)
        except Exception:  # noqa: BLE001 数据库一时问不到：先用过期的那一份顶着，连过期的都没有才报错
            log.exception("查不到通道里哪些地址要拦")
            return service.gate_cache.stale()

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        websocket = scope["type"] == "websocket"

        async def refuse(status: int, code: str, message: str, extra: list[tuple[bytes, bytes]] | None = None) -> None:
            if websocket:                    # 还没握手就关掉：对方收到的是 403，说不了更多的话
                await send({"type": "websocket.close", "code": 1008})
                return
            for msg in _json(status, code, message, extra):
                await send(msg)

        ips = {str((scope.get("client") or ("",))[0] or "").strip()}
        ips.update(value.decode("latin-1").strip() for name, value in scope.get("headers") or [] if name == b"x-real-ip")
        ips = {ip for ip in ips if _could_be_tunnel(ip)}
        if ips:
            gate = await self._gate()
            if gate is None:
                await refuse(503, "REMOTE_GATE_UNAVAILABLE", "服务暂时不可用，请稍后再试")
                return
            if not ips.isdisjoint(gate.doors):
                path = (scope.get("path") or "").rstrip("/").lower()
                if websocket or not (scope.get("method") == "POST" and path == ENROLL_PATH):
                    await refuse(403, "DOORBELL_ONLY", "请先在 RTQEN 客户端里登录")
                    return
            elif not ips.isdisjoint(gate.blocked):
                # 客户端看到这个头，就知道是自己的钥匙被收回了，会把钥匙删掉、回到登录页
                await refuse(403, "REMOTE_KEY_REVOKED", "这台电脑的登录已经失效了，请重新登录",
                             [(b"x-rtqen-key", b"revoked")])
                return
        await self.app(scope, receive, send)


def install(app) -> None:  # noqa: ANN001
    """把通道把关加到应用上（加过了就不再加）。要在应用开始收请求之前调。"""
    if getattr(app.state, "remote_gate_installed", False):
        return
    app.add_middleware(RemoteGateMiddleware)
    app.state.remote_gate_installed = True
