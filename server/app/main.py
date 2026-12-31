"""后端入口：``create_app()``。

本机开发启动：``JWT_ALLOW_INSECURE_DEV_KEY=true uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8290``
（那个开关放行公开的默认密钥和管理员默认口令，所以只绑本机。要让别的机器连，就别开它，配好 JWT_SIGNING_KEY 和 SEED_ADMIN_PASSWORD。）
（本机开发一律用 8290：界面的开发转发、goose 找工具的默认地址都指着它。）

各块怎么挂上来（地基不用改）：
- ``app/modules/<块>/models.py``：建表前自动引入；
- ``app/modules/<块>/router.py``：里面的 ``router``（一个）和/或 ``routers``（一组）自动挂上；
- ``app/modules/<块>/seed.py``：里面的 ``seed(db)`` 启动时跑（要能反复跑）；可选 ``ORDER``，小的先跑，默认 100；
- ``app/tools/server.py``：有 ``mount(app)`` 就调（给 goose 的工具挂在 /mcp）；
- ``app/goose/router.py``：有 ``router`` 就挂；
- ``app/tools``、``app/goose`` 这两个包和各块一样收：``models.py``（建表前引入）、``seed.py``（``seed(db)``、``ORDER``）、
  ``startup.py``（只放启停的钩子，没有接口要挂时用）；
- 工具：``app/tools/*_tools.py`` 和 ``app/modules/<块>/tools.py`` 在挂 /mcp 之前自动引入（里面用 ``@tool`` 登记的工具
  就进了清单，不用去改 ``app/tools/server.py``）；
- 上面任何一个 router.py / server.py / startup.py 里有 ``on_startup(app)``、``on_shutdown(app)``（普通函数或 async 都行）就在启停时调；
  有 ``lifespan(app)``（返回 async 上下文管理器，比如 ``@asynccontextmanager`` 包的）就在整个运行期间开着；
- 中间件：哪个包（各块、``app/goose``、``app/tools``）里有 ``middleware.py``、里面有 ``install(app)``，建应用时就调它，
  在里面 ``app.add_middleware(...)``。按包的先后调（各块按名字，然后 goose、工具），后加的套在更外面。
  不要在启动钩子里去包 ``app.middleware_stack``。

模块还没写的不影响启动；写了但引入时报错的会直接报出来，不会被吞掉。
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import APIRouter, FastAPI

from app.core import db as core_db
from app.core.config import settings
from app.core.errors import install_error_handlers
from app.goose.settings import goose_settings

log = logging.getLogger("rtqen.main")


def _import_if_exists(name: str) -> ModuleType | None:
    """这个模块有就引进来，没有返回 None；有但引入出错照常抛。"""
    try:
        spec = importlib.util.find_spec(name)
    except ModuleNotFoundError as e:   # 上一级的包都还没有
        if e.name and (name == e.name or name.startswith(e.name + ".")):
            return None
        raise
    if spec is None:
        return None
    return importlib.import_module(name)


def module_names() -> list[str]:
    """app/modules 下面有哪些块（按名字排，accounts 排最前）。"""
    import app.modules as pkg

    names: set[str] = set()
    for base in pkg.__path__:
        for d in Path(base).iterdir():
            # 是个文件夹、里面有 .py 就算一块（忘了放 __init__.py 的也认）
            if d.is_dir() and d.name.isidentifier() and not d.name.startswith("_") and any(d.glob("*.py")):
                names.add(d.name)
    return sorted(names, key=lambda n: (n != "accounts", n))


# 不在 app/modules 下面、但也要一起建表、放初始数据、挂启停钩子的包
EXTRA_PACKAGES = ("app.goose", "app.tools")


def packages() -> list[str]:
    """要收的包：各块（accounts 最前），然后是接 goose 的、给 goose 用的工具。"""
    return [f"app.modules.{name}" for name in module_names()] + list(EXTRA_PACKAGES)


def import_models() -> None:
    """把每个包的 models.py 都引进来，建表才看得全。"""
    for pkg in packages():
        _import_if_exists(f"{pkg}.models")


def tool_module_names() -> list[str]:
    """放工具的文件：app/tools 下名字以 _tools 结尾的，和各块自己的 tools.py。"""
    names: list[str] = []
    try:
        import app.tools as pkg
    except ModuleNotFoundError:
        pkg = None
    if pkg is not None:
        found: set[str] = set()
        for base in pkg.__path__:
            found.update(f.stem for f in Path(base).glob("*_tools.py") if f.stem.isidentifier())
        names.extend(f"app.tools.{n}" for n in sorted(found))
    names.extend(f"app.modules.{n}.tools" for n in module_names())
    return names


def import_tools() -> None:
    """把放工具的文件都引进来（引入时 ``@tool`` 就登记好了）。"""
    for name in tool_module_names():
        _import_if_exists(name)


def run_seeds() -> None:
    seeds: list[tuple[int, str, Any]] = []
    for pkg in packages():
        mod = _import_if_exists(f"{pkg}.seed")
        fn = getattr(mod, "seed", None) if mod else None
        if callable(fn):
            seeds.append((int(getattr(mod, "ORDER", 100)), pkg, fn))
    for _, name, fn in sorted(seeds, key=lambda s: (s[0], s[1])):
        with core_db.session_scope() as session:
            fn(session)


def _routers_of(mod: ModuleType) -> list[APIRouter]:
    out: list[APIRouter] = []
    one = getattr(mod, "router", None)
    if isinstance(one, APIRouter):
        out.append(one)
    for r in getattr(mod, "routers", None) or []:
        if isinstance(r, APIRouter) and r not in out:
            out.append(r)
    return out


async def _call(fn: Any, app: FastAPI) -> None:
    result = fn(app)
    if inspect.isawaitable(result):
        await result


def install_middleware(app: FastAPI) -> list[str]:
    """各包的 ``middleware.py`` 里有 ``install(app)`` 就调；返回调了哪几个包的。"""
    done: list[str] = []
    for pkg in packages():
        mod = _import_if_exists(f"{pkg}.middleware")
        fn = getattr(mod, "install", None) if mod else None
        if callable(fn):
            fn(app)
            done.append(pkg)
    return done


def create_app() -> FastAPI:
    settings.check()
    goose_settings.check(dev=settings.jwt_allow_insecure_dev_key)

    hooked: list[ModuleType] = []

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            for mod in hooked:
                if callable(getattr(mod, "lifespan", None)):
                    await stack.enter_async_context(mod.lifespan(app))
                if callable(getattr(mod, "on_startup", None)):
                    await _call(mod.on_startup, app)
            try:
                yield
            finally:
                for mod in reversed(hooked):
                    if callable(getattr(mod, "on_shutdown", None)):
                        try:
                            await _call(mod.on_shutdown, app)
                        except Exception:  # noqa: BLE001 关的时候一个出错不耽误别的
                            log.exception("关闭时出错：%s", mod.__name__)

    # 接口说明的网页（/docs、/redoc、/openapi.json）谁都能看，等于把全部接口摊开：只在本机开发时开
    dev = settings.jwt_allow_insecure_dev_key
    app = FastAPI(title="rtqen 管家后端", lifespan=lifespan,
                  docs_url="/docs" if dev else None, redoc_url="/redoc" if dev else None,
                  openapi_url="/openapi.json" if dev else None)
    install_error_handlers(app)
    app.add_middleware(core_db.ReleaseDbMiddleware)      # 最先加 = 套在最里面，贴着接口

    # 表和初始数据
    import_models()
    engine = core_db.get_engine()
    if settings.db_auto_create:
        core_db.Base.metadata.create_all(engine)
    run_seeds()

    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    # 各块的接口
    for name in module_names():
        mod = _import_if_exists(f"app.modules.{name}.router")
        if mod is None:
            continue
        for r in _routers_of(mod):
            app.include_router(r)
        hooked.append(mod)

    # 各处写的工具先都登记上，再挂 /mcp
    import_tools()

    # 接 goose 的、给 goose 用的工具：startup.py（只有启停钩子）、router.py（接口）、server.py（MCP，挂在 /mcp）
    for pkg in EXTRA_PACKAGES:
        mod = _import_if_exists(f"{pkg}.startup")
        if mod is not None:
            hooked.append(mod)
        mod = _import_if_exists(f"{pkg}.router")
        if mod is not None:
            for r in _routers_of(mod):
                app.include_router(r)
            hooked.append(mod)
        mod = _import_if_exists(f"{pkg}.server")
        if mod is not None:
            if callable(getattr(mod, "mount", None)):
                mod.mount(app)
            hooked.append(mod)

    # 各包要加的中间件（应用还没开始收请求，这时候加才是正路）
    install_middleware(app)

    return app
