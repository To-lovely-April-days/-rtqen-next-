"""连接和事务占多久。PostgreSQL 上一个没收尾的事务会一直占着连接（还可能占着锁），连接就那么多，占满了整个后端都停。

- 发流、等模型、慢慢下载大文件的时候，手里不能还捏着数据库连接；
- 一大批请求同时来，每个都要再开第二个连接记操作记录，也不能互相等死。
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.core import db as core_db
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.modules.accounts.models import AppUser, Company

pytestmark = pytest.mark.file_db


@pytest.fixture()
def busy(app):
    """现在有几个连接借出去了。"""
    pool = core_db.get_engine().pool
    base = pool.checkedout()
    return lambda: pool.checkedout() - base


def _routes(app, busy, seen):
    @app.get("/_t/stream")
    async def stream(me: CurrentUser = Depends(current_user)):  # noqa: ARG001
        async def body():
            seen.append(busy())
            yield "x"
        return StreamingResponse(body())

    @app.get("/_t/slow")
    async def slow(me: CurrentUser = Depends(current_user)):  # noqa: ARG001
        seen.append(busy())
        return {"ok": True}

    @app.get("/_t/download")
    def download(me: CurrentUser = Depends(current_user), db=Depends(get_db)):
        name = db.get(AppUser, me.id).username          # 查过库再开始发

        async def body():
            seen.append(busy())
            yield name
        return StreamingResponse(body())


@pytest.mark.parametrize("path", ["/_t/stream", "/_t/slow", "/_t/download"])
def test_no_connection_is_held_while_streaming_or_waiting(app, admin_client, busy, path):
    seen: list[int] = []
    _routes(app, busy, seen)
    assert admin_client.get(path).status_code == 200
    assert seen == [0]
    assert busy() == 0


def test_changes_not_committed_are_still_thrown_away(app, admin_client):
    @app.get("/_t/forgot")
    def forgot(db=Depends(get_db)):
        db.scalars(select(Company)).first().name = "没提交的改动"
        db.flush()
        return {"ok": True}

    assert admin_client.get("/_t/forgot").status_code == 200
    with core_db.session_scope() as s:
        assert s.scalars(select(Company.name)).first() != "没提交的改动"


def test_a_crowd_of_requests_that_each_need_a_second_connection(app, auth_client, audit_rows):
    """每个请求都查过库、还要另开一个连接记「越权」。以前连接池只有 15 个，会互相等到超时。"""
    @app.get("/_t/secret")
    def secret(db=Depends(get_db), me: CurrentUser = Depends(require_permission("没有这项"))):  # noqa: ARG001
        return {}

    c = auth_client(role="presales")
    headers = {"Authorization": c.headers["Authorization"], "X-Terminal-Id": c.terminal_id}

    async def crowd():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", headers=headers, timeout=20) as h:
            return await asyncio.wait_for(asyncio.gather(*(h.get("/_t/secret") for _ in range(120))), 20)

    codes = {r.status_code for r in asyncio.run(crowd())}
    assert codes == {403}
    assert len(audit_rows("authz.denied")) == 120
