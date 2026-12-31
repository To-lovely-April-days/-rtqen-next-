"""数据库：Base、连接、会话。

- ``get_db()``：FastAPI 依赖，一个请求一个会话。**不自动提交**，业务代码改完自己 ``db.commit()``。
- ``session_scope()``：请求之外（后台任务、工具）用，正常结束自动提交，出错回滚。
- 写库前统一去掉空字符（PostgreSQL 的 text 和 jsonb 都不收 0x00），见 ``strip_nul``。
- ``UtcDateTime``：带时区的时间列。SQLite 不存时区，这个类型保证读出来一律是 UTC 的带时区时间。
- ``JSONType``：JSON 列（PostgreSQL 上是 jsonb）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, MetaData, create_engine, event, inspect, literal
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import QueuePool, StaticPool
from sqlalchemy.types import TypeDecorator
from starlette.requests import HTTPConnection

from app.core.config import settings

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

# 约束和索引的名字沿用老库的起法（pk_app_user、ix_app_user_username）
NAMING = {
    "pk": "pk_%(table_name)s",
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "fk": "fk_%(table_name)s_%(referred_table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


# 值是 None 时存成数据库的 NULL（不是 JSON 的 null）
JSONType = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class UtcDateTime(TypeDecorator):
    """带时区的时间。存的时候换成 UTC；读出来没有时区的（SQLite）当 UTC 补上。"""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> uuid.UUID:
    return uuid.uuid4()


# ── 去空字符 ─────────────────────────────────────────────

def strip_nul(s: str) -> str:
    """和老系统 TextSafe.StripNul 一样：去掉原样的 0x00，和 JSON 里转义成的「\\u0000」。"""
    if "\0" not in s and "\\u0000" not in s:
        return s
    return s.replace("\0", "").replace("\\u0000", "")


def clean_nul(value: Any) -> Any:
    """把一个值里 PostgreSQL 存不了的去掉（字典、列表往里走）：字符串里的 0x00、不是数的数。没有就原样返回。"""
    if isinstance(value, str):
        return value.replace("\0", "") if "\0" in value else value
    if isinstance(value, float) and not math.isfinite(value):
        return None          # JSON 里没有 NaN、无穷大：SQLite 照存，PostgreSQL 的 jsonb 直接报错
    if isinstance(value, dict):
        return {clean_nul(k): clean_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_nul(v) for v in value]
    return value


def _json_dumps(value: Any) -> str:
    # JSON 列：先把里面字符串的空字符去掉再转成文字（转完再删转义容易把 JSON 删坏）
    return json.dumps(clean_nul(value), ensure_ascii=False, default=_json_default)


def _json_default(o: Any) -> Any:
    if isinstance(o, uuid.UUID):
        return str(o)
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    raise TypeError(f"不能存成 JSON：{type(o).__name__}")


def _clean_params(params: Any) -> Any:
    if isinstance(params, dict):
        if any(isinstance(v, str) and "\0" in v for v in params.values()):
            return {k: (v.replace("\0", "") if isinstance(v, str) else v) for k, v in params.items()}
        return params
    if isinstance(params, (tuple, list)):
        if any(isinstance(v, (dict, tuple, list)) for v in params):  # 一次写多行
            return type(params)(_clean_params(p) for p in params)
        if any(isinstance(v, str) and "\0" in v for v in params):
            return type(params)(v.replace("\0", "") if isinstance(v, str) else v for v in params)
    return params


def _install_listeners(engine: Engine) -> None:
    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _strip(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        return statement, _clean_params(parameters)

    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()


# ── 连接和会话 ───────────────────────────────────────────

# PostgreSQL 的连接池：平时留 10 个，忙的时候最多 60 个。同时干活的线程有 40 来个，每个手里一个、记操作记录时再临时要一个，
# 所以总数要明显多过 40，不然会互相等死；又要少于 PostgreSQL 的 max_connections（默认 100），给备份和手工连库留几个。
POOL_SIZE, POOL_OVERFLOW = 10, 50

_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None
_anchor = None  # 内存库要一直留一个连接开着，不然库就没了


def init_engine(url: str | None = None) -> Engine:
    """按地址建连接（再调一次就换库，测试每个用例换一个新的内存库）。"""
    global _engine, _factory, _anchor
    dispose_engine()
    url = url or settings.database_url
    # hide_parameters：数据库报错时，错误信息（会进日志）里不带这条语句的参数：里面可能有口令哈希、密钥、资料原文
    kwargs: dict[str, Any] = {"echo": settings.db_echo, "json_serializer": _json_dumps, "hide_parameters": True}
    memory_shared = False
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if "mode=memory" in url:
            # 共用的内存库：可以开多个连接（审计单独一个连接），测试用这种
            kwargs["poolclass"] = QueuePool
            memory_shared = True
        elif ":memory:" in url or url.rstrip("/") == "sqlite+pysqlite:" or url.endswith("://"):
            # 普通内存库只有一个连接：审计和业务共用它，「业务回滚不丢审计」在这种库上不成立
            kwargs["poolclass"] = StaticPool
        else:
            path = url.split("///", 1)[-1].split("?", 1)[0]
            if path and not path.startswith("file:"):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
    else:
        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"], kwargs["max_overflow"] = POOL_SIZE, POOL_OVERFLOW
    engine = create_engine(url, **kwargs)
    _install_listeners(engine)
    if memory_shared:
        _anchor = engine.connect()
    _engine = engine
    _factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=True)
    return engine


def dispose_engine() -> None:
    global _engine, _factory, _anchor
    if _anchor is not None:
        _anchor.close()
        _anchor = None
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _factory = None


def get_engine() -> Engine:
    if _engine is None:
        init_engine()
    assert _engine is not None
    return _engine


def new_session() -> Session:
    """新开一个会话（自己负责关）。一般用 get_db / session_scope，不直接用这个。"""
    get_engine()
    assert _factory is not None
    return _factory()


def create_tables(engine: Engine) -> list[str]:
    """建还没有的表；已有的表缺了列就补上（``create_all`` 只建表，不管列）。返回补了哪些列。

    只加列：不改、不删已有的列，也不补索引和外键。不许为空的列要有写死的默认值，老的行就填它；没有就报错，不猜。
    """
    Base.metadata.create_all(engine)
    added: list[str] = []
    with engine.begin() as conn:
        look = inspect(conn)
        for table in Base.metadata.sorted_tables:
            have = {c["name"] for c in look.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                quote = engine.dialect.identifier_preparer
                sql = (f"ALTER TABLE {quote.format_table(table)} ADD COLUMN {quote.format_column(col)} "
                       f"{col.type.compile(dialect=engine.dialect)}")
                if not col.nullable:
                    if col.default is None or not col.default.is_scalar:
                        raise RuntimeError(f"{table.name}.{col.name} 不许为空又没有默认值，没法给已有的表自动补上")
                    value = literal(col.default.arg, col.type).compile(
                        dialect=engine.dialect, compile_kwargs={"literal_binds": True})
                    sql += f" DEFAULT {value} NOT NULL"
                conn.exec_driver_sql(sql)
                added.append(f"{table.name}.{col.name}")
    if added:
        logging.getLogger("rtqen.db").warning("数据库里缺的列已经补上：%s", "、".join(added))
    return added


_SCOPE_KEY = "rtqen.db_sessions"


def get_db(conn: HTTPConnection = None) -> Iterator[Session]:  # type: ignore[assignment]  # conn 由 FastAPI 给
    """FastAPI 依赖：``db: Session = Depends(get_db)``。不自动提交。"""
    db = new_session()
    if conn is not None:
        conn.scope.setdefault(_SCOPE_KEY, []).append(db)     # 开始往外发回答时由 ReleaseDbMiddleware 收尾
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


class ReleaseDbMiddleware:
    """开始往外发回答的那一刻，就把这个请求的事务收掉、连接还回池里。

    FastAPI 要等整个回答发完才收 ``get_db``：对话的流要发几分钟，大文件碰上慢的网也要很久，这期间一直占着一个连接和
    一个没收尾的事务，几十个人同时用连接就占满了。没提交的改动本来最后也是丢掉，这里只是早一点丢。
    发流的过程中再用这个会话也行，它会重新要一个连接。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def release_then_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                for db in scope.get(_SCOPE_KEY, ()):
                    if db.in_transaction():
                        await asyncio.to_thread(db.rollback)
            await send(message)

        await self.app(scope, receive, release_then_send)


@contextmanager
def session_scope() -> Iterator[Session]:
    """请求之外用：``with session_scope() as db: ...``，正常结束提交，出错回滚。"""
    db = new_session()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def memory_url(name: str | None = None) -> str:
    """一个新的、能开多个连接的 SQLite 内存库地址（测试用）。"""
    name = name or f"rtqen_{uuid.uuid4().hex}"
    return f"sqlite+pysqlite:///file:{name}?mode=memory&cache=shared&uri=true"
