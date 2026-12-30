"""启动时自动收集各块：没写的不碍事，写了的挂得上。"""
import types
from contextlib import asynccontextmanager

from fastapi import APIRouter
from fastapi.testclient import TestClient

from app import main
from app.core import db as core_db


def test_missing_modules_are_tolerated():
    assert main._import_if_exists("app.modules.no_such_block.router") is None
    assert main._import_if_exists("app.modules.accounts.no_such_file") is None
    assert main._import_if_exists("app.no_such_package.router") is None
    assert main.module_names()[0] == "accounts"


def test_optional_mounts_routers_and_lifecycle_hooks(monkeypatch):
    events: list[str] = []

    goose_router = APIRouter()

    @goose_router.get("/api/chat/ping")
    def ping():
        return {"pong": True}

    extra = APIRouter()

    @extra.get("/api/extra")
    def extra_route():
        return {"extra": True}

    goose = types.ModuleType("app.goose.router")
    goose.router = goose_router
    goose.routers = [goose_router, extra]          # 重复的只挂一次
    goose.on_startup = lambda app: events.append("goose up")

    async def goose_down(app):
        events.append("goose down")

    goose.on_shutdown = goose_down

    tools = types.ModuleType("app.tools.server")

    def mount(app):
        @app.get("/mcp/ping")
        def mcp_ping():
            return {"mcp": True}

    @asynccontextmanager
    async def lifespan(app):
        events.append("tools enter")
        yield
        events.append("tools exit")

    tools.mount = mount
    tools.lifespan = lifespan

    real = main._import_if_exists
    fakes = {"app.goose.router": goose, "app.tools.server": tools}
    monkeypatch.setattr(main, "_import_if_exists", lambda name: fakes.get(name) or real(name))

    core_db.init_engine(core_db.memory_url())
    try:
        app = main.create_app()
        with TestClient(app) as c:
            assert c.get("/api/chat/ping").json() == {"pong": True}
            assert c.get("/api/extra").json() == {"extra": True}
            assert c.get("/mcp/ping").json() == {"mcp": True}
            assert c.get("/healthz").status_code == 200
            assert events == ["goose up", "tools enter"]
        assert events == ["goose up", "tools enter", "goose down", "tools exit"]
    finally:
        core_db.dispose_engine()
