"""「商机线索」页的接口（老系统 LeadsController）：每天用联网搜索找到的招标、采购、采购意向、环评公告，销售在这里看、点开原文。

内部员工都能看（``qa.internal``）；改关键词、手动找一轮要有「系统设置」的权限（``system.config``）。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.leads import rules
from app.modules.leads.service import CONFIG_KEYWORDS, ENGINE_NAMES, _parse_time, service

log = logging.getLogger("rtqen.leads")

router = APIRouter(prefix="/api/leads", tags=["leads"])


def _when(t: datetime) -> str:
    """北京时间，写成「12 月 30 日 09:05」。"""
    b = t + timedelta(hours=8)
    return f"{b.month} 月 {b.day} 日 {b:%H:%M}"


@router.get("")
def get_leads(me: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    if not me.has(P.QA_INTERNAL):
        raise ApiError.forbidden("FORBIDDEN", "你的账号看不了商机线索。")
    enabled = service.enabled()
    st = service.status()
    rows = service.leads()
    last_try = _parse_time(st.get("lastTry"))
    # 页面顶上那句说明：什么时候找的、有没有没找成、哪些搜索引擎没回应
    notes: list[str] = []
    if not enabled:
        notes.append("商机线索在后台关着，不会自动去找。")
    elif last_try is None:
        notes.append("还没有找过。服务启动几分钟后会自动找第一轮，要几分钟。")
    elif st.get("error") is not None:
        notes.append(f"上一次（{_when(last_try)}）没找成：{st['error']}。" + ("下面是之前找到的。" if rows else ""))
    else:
        notes.append(f"上次找是 {_when(last_try)}，新找到 {st.get('added') or 0} 条。每天自动找一轮。")
    down = [ENGINE_NAMES.get(e, e) for e in (st.get("enginesDown") or [])]
    if down:
        notes.append("这几个搜索引擎上次没回应：" + "、".join(down) + "，所以能搜到的会少一些。")
    return {
        "enabled": enabled,
        "canManage": me.has(P.SYSTEM_CONFIG),
        "running": service.running,
        "keywords": service.keywords(),
        "note": "".join(notes),
        # 页面自己排版用的：上次去找的时间、上次找成的时间、没找成的原因、上一轮新找到几条、没回应的搜索引擎（中文名）
        "lastTry": st.get("lastTry"),
        "lastOk": st.get("lastOk"),
        "error": st.get("error"),
        "added": st.get("added") or 0,
        # 上一轮因为公告日期太早没收、或者从已有的里清掉的条数
        "dropped": st.get("dropped") or 0,
        # 公告日期超过这么多天的不收（页面上照这个数说）
        "maxAgeDays": rules.MAX_AGE_DAYS,
        "enginesDown": down,
        "counts": {t: sum(1 for r in rows if r["type"] == t) for t in rules.TYPES},
        "leads": rows,
    }


def _refresh_in_background() -> None:
    try:
        service.refresh_now()
    except Exception:  # noqa: BLE001
        log.exception("商机线索：手动找一轮出错")


@router.post("/refresh")
def refresh(me: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """现在找一轮（要几分钟，在后台跑，页面过一会儿再取）。正在找、或者半小时内找过，就不找并说明原因。"""
    if not me.has(P.SYSTEM_CONFIG):
        raise ApiError.forbidden("FORBIDDEN", "手动找一轮要有系统设置的权限。")
    why = service.why_not_now()
    if why is not None:
        return {"started": False, "message": why}
    # 请求先回去，找线索在后台接着跑
    threading.Thread(target=_refresh_in_background, name="leads-refresh", daemon=True).start()
    return {"started": True, "message": "开始找了，要几分钟，过一会儿这一页会自己更新。"}


class KeywordsBody(CamelModel):
    keywords: str | None = None


@router.put("/keywords")
def set_keywords(body: KeywordsBody, me: CurrentUser = Depends(current_user),
                 db: Session = Depends(get_db)) -> dict[str, Any]:
    """改关键词（逗号、顿号、换行隔开，最多 12 个，每个 2 到 20 个字）。空着就恢复默认的那几个。下一轮开始用。"""
    if not me.has(P.SYSTEM_CONFIG):
        raise ApiError.forbidden("FORBIDDEN", "改关键词要有系统设置的权限。")
    raw = (body.keywords or "").strip()
    words = rules.keywords(raw)
    runtime_config.set_value(db, CONFIG_KEYWORDS, "" if not raw else ",".join(words), me.id)
    db.commit()
    return {"keywords": words}


# ═══ 后台 ═════════════════════════════════════════════════
# 每天找一轮。每半小时看一眼到没到点：找成了的 20 小时后再找，没找成的 2 小时后再试，都由 service 自己把着。
# 程序自己出了错（比如存不进文件）就歇 2 小时再来，不会一直连着去搜。

FIRST_WAIT = 6 * 60
LOOK_EVERY = 30 * 60
AFTER_ERROR = 2 * 60 * 60


async def _worker() -> None:
    await asyncio.sleep(FIRST_WAIT)
    while True:
        wait = LOOK_EVERY
        try:
            await asyncio.to_thread(service.refresh_if_due)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("商机线索：找线索出错")
            wait = AFTER_ERROR
        await asyncio.sleep(wait)


@asynccontextmanager
async def lifespan(app):  # noqa: ANN001
    service.stop.clear()
    task = asyncio.create_task(_worker())
    try:
        yield
    finally:
        service.stop.set()       # 正在找的那一轮在下一个停顿处收手
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
