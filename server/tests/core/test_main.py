"""启动时自动收集各块：没写的不碍事，写了的挂得上。"""
import types
from contextlib import asynccontextmanager

from fastapi import APIRouter
from fastapi.testclient import TestClient

from app import main
from tests import dbs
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

    dbs.init_fresh()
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


def test_tools_and_goose_packages_are_collected_like_modules(monkeypatch):
    """app/tools、app/goose 下的 models / seed / startup 和各块一样收：表一起建，初始数据一起放，启停钩子一起调。"""
    from sqlalchemy import inspect as sa_inspect

    assert main.packages()[0] == "app.modules.accounts"
    assert main.packages()[-2:] == ["app.goose", "app.tools"]

    events: list[str] = []
    asked: list[str] = []

    tools_seed = types.ModuleType("app.tools.seed")
    tools_seed.ORDER = 5
    tools_seed.seed = lambda db: events.append("tools seed")
    goose_seed = types.ModuleType("app.goose.seed")
    goose_seed.seed = lambda db: events.append("goose seed")
    goose_startup = types.ModuleType("app.goose.startup")
    goose_startup.on_startup = lambda app: events.append("goose startup")
    goose_startup.on_shutdown = lambda app: events.append("goose shutdown")
    tools_startup = types.ModuleType("app.tools.startup")

    @asynccontextmanager
    async def lifespan(app):
        events.append("tools enter")
        yield
        events.append("tools exit")

    tools_startup.lifespan = lifespan

    real = main._import_if_exists
    fakes = {"app.tools.seed": tools_seed, "app.goose.seed": goose_seed,
             "app.goose.startup": goose_startup, "app.tools.startup": tools_startup}

    def fake_import(name):
        asked.append(name)
        return fakes.get(name) or real(name)

    monkeypatch.setattr(main, "_import_if_exists", fake_import)

    dbs.init_fresh()
    try:
        app = main.create_app()
        assert {"app.tools.models", "app.goose.models"} <= set(asked)
        # 工具那块的两张表和别的表一起建好了（不用等它自己的 mount 去建）
        tables = set(sa_inspect(core_db.get_engine()).get_table_names())
        assert {"tool_conv", "tool_conv_item", "app_user"} <= tables
        assert events == ["tools seed", "goose seed"]               # ORDER 小的先跑
        with TestClient(app):
            assert events[2:] == ["goose startup", "tools enter"]
        assert events[4:] == ["goose shutdown", "tools exit"]
    finally:
        core_db.dispose_engine()


def test_tool_tables_are_created_by_core_even_if_the_mcp_entry_is_absent(monkeypatch):
    from sqlalchemy import inspect as sa_inspect

    real = main._import_if_exists
    monkeypatch.setattr(main, "_import_if_exists", lambda name: None if name == "app.tools.server" else real(name))
    dbs.init_fresh()
    try:
        main.create_app()
        assert {"tool_conv", "tool_conv_item"} <= set(sa_inspect(core_db.get_engine()).get_table_names())
    finally:
        core_db.dispose_engine()


def test_tool_files_are_imported_before_the_mcp_entry_is_mounted(monkeypatch):
    """app/tools/*_tools.py 和各块的 tools.py 自动引入：新加工具不用去改 app/tools/server.py。"""
    names = main.tool_module_names()
    assert {"app.tools.kb_tools", "app.tools.calc_tools", "app.tools.web_tools", "app.tools.card_tools"} <= set(names)
    assert "app.modules.accounts.tools" in names and "app.tools.server" not in names

    order: list[str] = []
    block_tools = types.ModuleType("app.modules.accounts.tools")
    tools = types.ModuleType("app.tools.server")
    tools.mount = lambda app: order.append("mount")

    real = main._import_if_exists

    def fake_import(name):
        if name == "app.modules.accounts.tools":
            order.append("block tools")
            return block_tools
        if name == "app.tools.server":
            return tools
        return real(name)

    monkeypatch.setattr(main, "_import_if_exists", fake_import)
    dbs.init_fresh()
    try:
        main.create_app()
        assert order == ["block tools", "mount"]
    finally:
        core_db.dispose_engine()


def test_api_description_pages_only_with_the_dev_switch(monkeypatch):
    from app.core.config import settings

    pages = ("/docs", "/redoc", "/openapi.json")
    monkeypatch.setattr(settings, "seed_admin_password", "Own-first-pass-9")
    for dev, status in ((True, 200), (False, 404)):
        monkeypatch.setattr(settings, "jwt_allow_insecure_dev_key", dev)
        dbs.init_fresh()
        try:
            c = TestClient(main.create_app())
            assert [c.get(p).status_code for p in pages] == [status] * 3
            assert c.get("/healthz").status_code == 200
        finally:
            core_db.dispose_engine()
            dbs.drop_used()
