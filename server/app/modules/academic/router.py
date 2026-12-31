"""「学术发现」的接口（老系统 AcademicController）。地址、字段和老后端一样。"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.db import get_db, session_scope
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.academic import cn_journals, journal_covers, service
from app.modules.discover import covers
from app.modules.home.cache import cache

router = APIRouter(prefix="/api/academic", tags=["academic"])


class SubBody(CamelModel):
    kind: str | None = None
    lang: str | None = None
    key: str | None = None
    name: str | None = None


class MarkBody(CamelModel):
    card: dict[str, Any] | None = None


class ZhBody(CamelModel):
    ids: list[str] | None = None


class BriefBody(CamelModel):
    force: bool = False


# ── 订阅 ────────────────────────────────────────────────

@router.get("/subs")
def subs(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return [service.sub_row(s) for s in service.list_subs(db, me)]


@router.post("/subs")
def add_sub(body: SubBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.add_sub(db, me, body.kind, body.lang, body.key, body.name)


@router.delete("/subs/{sub_id:uuid}")
def delete_sub(sub_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    service.delete_sub(db, me, sub_id)
    return Response(status_code=200)


@router.get("/feed")
def feed(sub: str | None = Query(None), page: int = Query(1), me: CurrentUser = Depends(current_user),
         db: Session = Depends(get_db)):
    return service.feed(db, me, sub, page)


# ── 期刊库 ───────────────────────────────────────────────

@router.get("/explore")
def explore(scope: str | None = Query(None), q: str | None = Query(None), journal: str | None = Query(None),
            page: int = Query(1), me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.explore(db, me, scope, q, journal, page)


@router.get("/authors")
def authors(q: str | None = Query(None), me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.find_authors(db, me, q)


@router.get("/journal-cover/{source_id}")
def journal_cover(source_id: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """期刊封面小图；没有就 404（前端显示刊名缩写）。"""
    if not journal_covers.is_source_id(source_id):
        raise ApiError.not_found("NOT_FOUND", "没有封面")
    mailto = service.mailto_of(db)
    db.close()                                     # 找图要连外网，别占着数据库连接
    img = journal_covers.get(source_id, mailto)
    if img is None:
        raise ApiError.not_found("NOT_FOUND", "没有封面")
    return Response(content=img, media_type=covers.content_type(img) or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=604800"})


# ── 收藏、点赞 ────────────────────────────────────────────

@router.put("/marks/{work_id}/{kind}")
def mark(work_id: str, kind: str, body: MarkBody | None = None, me: CurrentUser = Depends(current_user),
         db: Session = Depends(get_db)):
    service.mark(db, me, work_id, kind, body.card if body else None)
    return Response(status_code=200)


@router.delete("/marks/{work_id}/{kind}")
def unmark(work_id: str, kind: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    service.unmark(db, me, work_id, kind)
    return Response(status_code=200)


@router.get("/favs")
def favs(page: int = Query(1), me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.favs(db, me, page)


# ── 要问模型的两样 ─────────────────────────────────────────

@router.post("/zh")
async def zh(body: ZhBody, me: CurrentUser = Depends(current_user)):
    """给卡片配中文标题和一两句中文要点。一次最多 12 篇。"""
    return await service.translate(me, body.ids)


@router.post("/brief")
async def brief(body: BriefBody | None = None, me: CurrentUser = Depends(current_user)):
    """AI 速览。一人一天一份，点「重新生成」才重写。"""
    key, today = service.brief_key(me)
    if not (body and body.force):
        hit = cache.get(key)
        if hit is not None:
            return hit

    def load():
        with session_scope() as db:
            return service.brief_papers(db, me)

    papers = await asyncio.to_thread(load)
    return await service.brief(me, papers, key, today)


# ── 启停：每天去期刊官网取一次新论文 ───────────────────────────

async def on_startup(app) -> None:  # noqa: ANN001
    cn_journals.worker.start()


async def on_shutdown(app) -> None:  # noqa: ANN001
    await cn_journals.worker.stop()
