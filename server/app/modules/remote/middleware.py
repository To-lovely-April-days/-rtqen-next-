"""这块要加的中间件：桌面客户端的通道把关。建应用时由 ``app/main.py`` 调 ``install(app)``。"""
from __future__ import annotations

from app.modules.remote import gate


def install(app) -> None:  # noqa: ANN001
    gate.install(app)
