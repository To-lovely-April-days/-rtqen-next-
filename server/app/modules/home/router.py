"""首页（老系统 HomeController）：今天的问候和最要紧的几件正事、天气、资料库今天新增、这周我做成了。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.modules.home import service, weather

router = APIRouter(prefix="/api/home", tags=["home"])


@router.get("/today")
async def today(refresh: bool = Query(False), me: CurrentUser = Depends(current_user)):
    """refresh=true 是「换一批」，每天最多 3 次。"""
    return await service.today(me, refresh)


@router.get("/weather")
def home_weather(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """首页天气（公司所在城市，全公司共用）。没填城市、取不到时 ok=false，首页照旧。"""
    w = weather.today(db)
    return {"ok": False} if w is None else {"ok": True, **w}


@router.get("/docs-today")
def docs_today(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return {"count": service.docs_today(db, me)}


@router.get("/week")
def this_week(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """周五下午到周日首页上的「这周我做成了」：只给本人看，数字都是系统里真记下的。"""
    return service.this_week(db, me)
