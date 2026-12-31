"""从跑代码的容器、内置浏览器那两张网来的请求，后端一概不接。"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.tools import middleware


@pytest.fixture()
def gated(monkeypatch):
    monkeypatch.setattr(settings, "blocked_client_nets", "172.31.92.0/24,172.31.93.0/24")
    app = FastAPI()

    @app.get("/{path:path}")
    def anything(path: str):
        return {"path": path}

    middleware.install(app)
    return app


@pytest.mark.parametrize("ip", ["172.31.92.5", "172.31.93.2", "::ffff:172.31.92.5"])
@pytest.mark.parametrize("path", ["/healthz", "/api/auth/login", "/mcp", "/internal/model/v1/models"])
def test_requests_from_the_tool_networks_are_refused(gated, ip, path):
    c = TestClient(gated, client=(ip, 50000), headers={"X-Real-IP": "192.168.1.5", "X-Forwarded-For": "192.168.1.5"})
    r = c.get(path)
    assert r.status_code == 403 and r.json()["code"] == "NET_NOT_ALLOWED"


@pytest.mark.parametrize("ip", ["172.31.90.3", "127.0.0.1", "10.213.0.2", "testclient"])
def test_everyone_else_is_not_affected(gated, ip):
    assert TestClient(gated, client=(ip, 50000)).get("/healthz").status_code == 200


def test_the_real_app_installs_it_outermost(monkeypatch, app):
    from app.main import create_app

    assert not any(m.cls is middleware.BlockedNetsGate for m in app.user_middleware)      # 没配就不加
    monkeypatch.setattr(settings, "blocked_client_nets", "172.31.92.0/24")
    assert create_app().user_middleware[0].cls is middleware.BlockedNetsGate
