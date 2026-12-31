"""桌面客户端的通道把关（老系统的 RemoteGateMiddleware）。

经云服务器中转进来的请求，来源地址就是那把钥匙在通道里的地址（中转保证了每把钥匙只能用自己的地址；
前面的 nginx 把它写在 ``X-Real-IP`` 里）。按这个地址拦两种：
门铃钥匙（编在客户端里、人人相同）只能碰「登录换钥匙」这一个入口；没发出去的、已经收回的钥匙什么都碰不了。
不是从通道来的请求（公司内网）地址对不上任何一把钥匙，不受影响。

写成纯 ASGI 的中间件。地基现在没有「加中间件」的口子，所以由这块的启动钩子（router.py 的 ``on_startup``）
调 ``install(app)``，把已经搭好的中间件栈再包一层。地基以后有了正式的口子，改成在那里
``app.add_middleware(RemoteGateMiddleware)`` 就行，这个类不用动。
"""
from __future__ import annotations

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
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        ip = ""
        for name, value in scope.get("headers") or []:
            if name == b"x-real-ip":
                ip = value.decode("latin-1").strip()
                break
        if ip:
            gate = await self._gate()
            if gate is None:
                for msg in _json(503, "REMOTE_GATE_UNAVAILABLE", "服务暂时不可用，请稍后再试"):
                    await send(msg)
                return
            if ip in gate.doors:
                path = (scope.get("path") or "").rstrip("/").lower()
                if not (scope.get("method") == "POST" and path == ENROLL_PATH):
                    for msg in _json(403, "DOORBELL_ONLY", "请先在 RTQEN 客户端里登录"):
                        await send(msg)
                    return
            elif ip in gate.blocked:
                # 客户端看到这个头，就知道是自己的钥匙被收回了，会把钥匙删掉、回到登录页
                for msg in _json(403, "REMOTE_KEY_REVOKED", "这台电脑的登录已经失效了，请重新登录",
                                 [(b"x-rtqen-key", b"revoked")]):
                    await send(msg)
                return
        await self.app(scope, receive, send)


def install(app) -> None:  # noqa: ANN001
    """把通道把关套到应用最外面（套过了就不再套）。"""
    if getattr(app.state, "remote_gate_installed", False):
        return
    stack = getattr(app, "middleware_stack", None)
    if stack is None:
        stack = app.build_middleware_stack()
    app.middleware_stack = RemoteGateMiddleware(stack)
    app.state.remote_gate_installed = True
