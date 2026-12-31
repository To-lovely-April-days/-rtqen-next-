"""挡住从工具容器那边来的请求：跑代码的沙箱、内置浏览器。

后端要连它们，就得和它们在同一张网上；反过来，员工（或者网页教坏了的助手）在里面跑的代码也就连得到后端的整个端口，
还能自己编来访地址这类请求头。它们没有理由找后端，所以从那两张网来的请求一概不接（``BLOCKED_CLIENT_NETS``）。

看的是 uvicorn 核过的来访地址。``FORWARDED_ALLOW_IPS`` 不能包住这些网段，也不能是 ``*``，不然容器自己带一个
``X-Forwarded-For`` 就冒充成别人了（compose 里只写了界面那张网）。

由 ``app/main.py`` 在建应用时调 ``install(app)``；工具这个包排在最后，所以套在最外面，先过这一道。
"""
from __future__ import annotations

import ipaddress
import json

from app.core.config import settings


class BlockedNetsGate:
    def __init__(self, app, nets) -> None:  # noqa: ANN001
        self.app = app
        self.nets = list(nets)

    def _blocked(self, scope) -> bool:  # noqa: ANN001
        client = scope.get("client")
        if not client:
            return False
        try:
            ip = ipaddress.ip_address(client[0])
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return any(ip in net for net in self.nets)

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] in ("http", "websocket") and self._blocked(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            body = json.dumps({"code": "NET_NOT_ALLOWED", "message": "这里不能访问后端"}, ensure_ascii=False).encode("utf-8")
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def install(app) -> None:  # noqa: ANN001
    nets = settings.blocked_nets
    if nets:
        app.add_middleware(BlockedNetsGate, nets=nets)
