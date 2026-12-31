"""回答旁边的预览面板直接用的几样：网页阅读模式、图片和网站图标代取、代码块里的 Python「运行」。

跟助手用的是同一套开关和角色名单（``app.tools.base.tool_allowed``）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db, utcnow
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.webpanel import fetch, reader
from app.modules.webpanel.common import releasing
from app.tools import base, services

router = APIRouter(prefix="/api/web")

MSG_NO_WEB = "没有打开网页的权限，或这个功能在系统设置里关了"
MSG_NO_PYTHON = "没有运行代码的权限，或计算环境在系统设置里关了"


def _can(tool: str, me: CurrentUser, db: Session) -> bool:
    spec = base.TOOLS.get(tool)
    return spec is not None and base.tool_allowed(spec, me, db)


def _web_user(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> CurrentUser:
    """能用「打开网页」的人。查完就把数据库连接还回去：后面要等外面的网站。"""
    if not _can("open_webpage", me, db):
        raise ApiError.forbidden("FORBIDDEN", MSG_NO_WEB)
    db.rollback()
    return me


@router.get("/caps")
def caps(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, bool]:
    """这个人在预览里能用哪些：读网页、运行 Python、内置浏览器。"""
    return {"web": _can("open_webpage", me, db), "python": _can("run_python", me, db), "browser": _can("browser_open", me, db)}


@router.get("/read")
def read(url: str = Query(default=""), me: CurrentUser = Depends(_web_user)) -> dict[str, Any]:
    """阅读模式：抓网页，拆成标题、段落、表格、图片块。打不开也回 200，原因在 note 里。"""
    try:
        raw = fetch.fetch_raw(url)
    except fetch.FetchError as e:
        return {"url": url, "ok": False, "note": f"打不开：{e}", "embeddable": False}
    if raw.note is not None:
        return {"url": raw.url, "ok": False, "note": raw.note, "embeddable": raw.embeddable}
    article = reader.read(raw.html, raw.url) if raw.is_html else reader.plain_article(raw.html, raw.host)
    write_audit("web.read", user=me, detail={"url": raw.url[:500], "blocks": len(article.blocks)})
    ok = bool(article.blocks)
    return {
        "url": raw.url, "ok": ok,
        "note": None if ok else "网页里没有读到正文（可能是靠脚本加载的页面），可以切到「可操作」或新窗口打开",
        "embeddable": raw.embeddable, "title": article.title, "site": article.site or raw.host, "published": article.published,
        "fetchedAt": utcnow(), "blocks": [b.as_dict() for b in article.blocks],
        "markdown": reader.to_markdown(article, raw.url),
    }


def _picture(p: fetch.Picture | None, seconds: int) -> Response:
    if p is None:
        raise ApiError.not_found("NOT_FOUND", "取不到这张图")
    return Response(p[0], media_type=p[1],
                    headers={"Cache-Control": f"private, max-age={seconds}", "X-Content-Type-Options": "nosniff"})


@router.get("/image")
def image(url: str = Query(default=""), me: CurrentUser = Depends(_web_user)) -> Response:
    """阅读模式里的图片：服务器代取，只回位图。"""
    return _picture(fetch.fetch_image(url), 3600)


@router.get("/favicon")
def favicon(host: str = Query(default=""), me: CurrentUser = Depends(_web_user)) -> Response:
    """网站图标：服务器代取，按网站缓存。"""
    return _picture(fetch.icons.get(host), 86400)


class PythonBody(CamelModel):
    code: str | None = None


@router.post("/python")
def python(body: PythonBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """代码块里的「运行」：跟助手的 run_python 用同一个隔离计算环境。"""
    if not _can("run_python", me, db):
        raise ApiError.forbidden("FORBIDDEN", MSG_NO_PYTHON)
    code = body.code or ""
    if not code.strip() or len(code) > 50_000:
        raise ApiError(400, "BAD_CODE", "代码为空或太长")
    url, timeout = services.sandbox_url(db), services.sandbox_timeout(db)
    try:
        with releasing(db):
            r = services.sandbox_run(url, code, timeout)
    except services.ServiceDown:
        raise ApiError(503, "SANDBOX_DOWN", "计算环境现在连不上") from None
    write_audit("web.python", "Success" if r.error is None else "Failed", user=me, detail={"chars": len(code), "seconds": r.seconds})
    return {"stdout": r.stdout[:20000], "error": r.error, "images": r.images, "seconds": r.seconds}
