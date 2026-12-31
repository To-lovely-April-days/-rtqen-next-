"""首页「为你推荐」的接口（老系统 DiscoverController）。

- GET /api/discover/topics            方向目录
- GET/PUT /api/discover/interests     本人选的方向
- GET /api/discover/recommend?page=1  推论文，一页 12 篇，穿插 4 份公司资料
- GET /api/discover/cover/{W…}        卡片上的论文图
- GET /api/discover/doc-cover/{编号}   公司资料的封面（现在做不了，核过权限后回 404，卡片显示文字）
"""
from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import get_db, session_scope
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.core.schemas import CamelModel
from app.modules.discover import catalog, covers, service
from app.modules.lit_tasks import sources

router = APIRouter(prefix="/api/discover", tags=["discover"])


class InterestsBody(CamelModel):
    interests: list[str] | None = None


@router.get("/topics")
def topics(me: CurrentUser = Depends(current_user)):
    return catalog.tree()


@router.get("/interests")
def get_interests(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.get_interests(db, me)


@router.put("/interests")
def put_interests(body: InterestsBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.put_interests(db, me, body.interests)


@router.get("/recommend")
async def recommend(page: int = Query(1), me: CurrentUser = Depends(current_user),
                    kb: KbGateway = Depends(get_kb_gateway)):
    """方向：先是从这个人的记忆里读出来的（最多 3 个），再是他选的方向；都没有就用「查机理」那一栏。"""
    page = max(1, min(20, page))

    def load():
        with session_scope() as db:
            return service.inputs(db, me)

    got = await asyncio.to_thread(load)
    from_memory = await service.memory_topics(me, got["memories"])
    all_topics = [*from_memory, *got["picked"]]

    def work():
        with session_scope() as db:
            return service.recommend(db, me, kb, all_topics, page, got["mailto"])

    return await asyncio.to_thread(work)


@router.get("/cover/{work_id}")
def cover(work_id: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """卡片上的论文图：出版社公开的图文摘要 / 图 1，没有就取开放全文里最大的一张插图。第一次慢一点；做好的存着。"""
    if not covers.is_work_id(work_id):
        raise ApiError.not_found("NOT_FOUND", "没有这张图")
    mailto = runtime_config.get_str(db, sources.CONFIG_MAILTO, "").strip()
    db.close()                                     # 找图要连外网，别占着数据库连接
    img = covers.get(work_id, mailto)
    if img is None:
        raise ApiError.not_found("NOT_FOUND", "没有这张图")
    return Response(content=img, media_type=covers.content_type(img) or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=604800"})


@router.get("/doc-cover/{doc_id:uuid}")
def doc_cover(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """公司资料的封面（资料第一页）。先过和打开原件同一套的权限；现在没有能把文件画成图的服务，一律回 404。"""
    from app.modules.documents import access
    from app.modules.documents.models import Document

    doc = db.get(Document, doc_id)
    if doc is None or not access.can_read(db, me, doc):
        raise ApiError.not_found("NOT_FOUND", "没有这份资料")
    raise ApiError.not_found("NO_COVER", "这份资料没有封面图")
