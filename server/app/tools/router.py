"""工具这块自己要给界面的接口（``app.main`` 发现这里的 ``routers`` 就挂上）。

``/api/browser/{对话编号}/…``：右边网页面板「可操作」（照搬老系统 BrowserController）——服务器上那个浏览器的画面、标签、
谁在操作；员工在画面上点和打字、后退前进刷新、「停下」、把网页下载的文件放进对话附件。
只有这条对话的主人能用，而且要有「内置浏览器」工具的权限（后台助手工具里的开关和角色）。
PPT 模板的接口在 ``app/modules/ppt_templates``。

等浏览器容器回话的时候不占着数据库连接：先把人、权限、对话核对完就把连接还回去（``_guard`` 最后的 ``db.rollback()``）。
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.tools import base, services
from app.tools import browser_rules as rules

log = logging.getLogger("rtqen.tools")

browser_router = APIRouter(prefix="/api/browser")
routers = [browser_router]

MSG_BUSY = "助手正在操作这一页，先点「停下」再动手"

# 测试里换成假的传输层（实时画面那一路是异步的，单独一个）
stream_transport: httpx.AsyncBaseTransport | None = None


# ── 内置浏览器 ───────────────────────────────────────

def _sid(session_id: uuid.UUID) -> str:
    return session_id.hex


def _guard(db: Session, me: CurrentUser, session_id: uuid.UUID) -> services.Browser:
    """核对：内置浏览器开着、这个人的角色能用；对话是本人的。核对完把数据库连接还回去。"""
    spec = base.TOOLS.get("browser_open")
    if spec is None or not base.tool_allowed(spec, me, db):
        raise ApiError(403, "FORBIDDEN", "内置浏览器没开，或你的角色不能用")
    try:
        from app.modules.chat import service as chat
    except ImportError:
        raise ApiError.not_found("NOT_FOUND", "找不到这个对话") from None
    if chat.owned_session(db, me, session_id) is None:
        raise ApiError.not_found("NOT_FOUND", "找不到这个对话")
    browser = services.Browser(db)
    db.rollback()                # 只读过，放开连接；后面等浏览器容器时不占着
    return browser


def _tab(tab: str) -> str:
    if not services.browser_id_ok(tab):
        raise ApiError.not_found("NOT_FOUND", "这个网页已经关了")
    return tab


def _fail(e: services.BrowserError) -> ApiError:
    return ApiError(e.status if 400 <= e.status < 600 else 502, "BROWSER", e.message)


def _info(t: services.TabInfo) -> dict[str, Any]:
    return {"tab": t.tab, "url": t.url, "title": t.title, "rev": t.rev}


def _accepted(name: str) -> bool:
    try:
        from app.modules.attachments import extract
    except ImportError:
        return False
    return Path(name).suffix.lower() in extract.EXTENSIONS


@browser_router.get("/stream")
async def stream(ticket: str = Query(default="")) -> Response:
    """实时画面（MJPEG）：拿票取流，原样转过去；员工关掉面板就断。不带登录头（<img> 带不了），认票。"""
    t = rules.activity.redeem(ticket)
    if t is None:
        return Response(status_code=403)
    sid, tab, _user, base_url = t[0], t[1], t[2], _stream_bases.get(ticket, "")
    if not base_url or not services.browser_id_ok(sid) or not services.browser_id_ok(tab):
        return Response(status_code=404)
    client = httpx.AsyncClient(transport=stream_transport, trust_env=False,
                               timeout=httpx.Timeout(None, connect=8.0))
    try:
        up = await client.send(client.build_request("GET", f"{base_url}/s/{sid}/t/{tab}/stream"), stream=True)
    except httpx.HTTPError:
        await client.aclose()
        return Response(status_code=404)
    if up.status_code >= 300:
        await up.aclose()
        await client.aclose()
        return Response(status_code=404)

    async def frames():
        try:
            async for chunk in up.aiter_raw():
                yield chunk
        except httpx.HTTPError:
            pass                                   # 浏览器那头断了
        finally:
            await up.aclose()
            await client.aclose()

    return StreamingResponse(frames(), media_type=up.headers.get("content-type") or "multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})   # 前面有 nginx 时别攒着


# 票 → 浏览器容器的地址（换票时读好，取流时就不用再查库）
_stream_bases: dict[str, str] = {}


@browser_router.get("/{session_id:uuid}/state")
def state(session_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """标签列表 + 每个标签谁在操作（主助手 0、子代理 1…）、在做什么。面板每秒拉一次。"""
    browser = _guard(db, me, session_id)
    sid = _sid(session_id)
    try:
        alive, tabs = browser.tabs(sid)
        downloads = browser.downloads(sid) if alive else []
    except services.BrowserError as e:
        raise _fail(e) from None
    marks = rules.activity.of(sid)
    return {
        "alive": alive, "stopped": rules.activity.stopped(sid),
        "downloads": [{"id": d.id, "name": d.name, "size": d.size, "ok": d.ok, "note": d.note, "tab": d.tab,
                       "accepted": _accepted(d.name)} for d in downloads],
        "tabs": [{"tab": t.tab, "url": t.url, "title": t.title, "rev": t.rev,
                  "who": marks[t.tab]["who"] if t.tab in marks else None,
                  "live": bool(marks.get(t.tab, {}).get("live")), "done": bool(marks.get(t.tab, {}).get("done")),
                  "label": marks.get(t.tab, {}).get("label")} for t in tabs],
    }


class OpenBody(CamelModel):
    url: str | None = None
    tab: str | None = None


@browser_router.post("/{session_id:uuid}/open")
def open_page(session_id: uuid.UUID, body: OpenBody, me: CurrentUser = Depends(current_user),
              db: Session = Depends(get_db)) -> dict[str, Any]:
    browser = _guard(db, me, session_id)
    url = (body.url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    if rules.blocked(url, [*rules.DEFAULT_BLOCKED, *browser.extra_block]):
        raise ApiError.rule("BLOCKED", "这个网站不让在内置浏览器里打开（网银、支付类，或管理员设了不让开）")
    tab = (body.tab or "").strip() or None
    if tab is not None:
        _tab(tab)
    try:
        info = browser.open(_sid(session_id), url, tab)
    except services.BrowserError as e:
        raise _fail(e) from None
    write_audit("browser.open", user=me, target_type="qa_session", target_id=str(session_id),
                detail={"url": info.url, "by": "user"})
    return _info(info)


class InputBody(CamelModel):
    kind: str | None = None
    x: float | None = None
    y: float | None = None
    text: str | None = None
    key: str | None = None
    dy: int | None = None


@browser_router.post("/{session_id:uuid}/t/{tab}/input")
def user_input(session_id: uuid.UUID, tab: str, body: InputBody, me: CurrentUser = Depends(current_user),
               db: Session = Depends(get_db)) -> dict[str, Any]:
    """员工在画面上的点击、打字、按键、滚动。助手正在操作这一页时先别动（要先点「停下」）。"""
    browser = _guard(db, me, session_id)
    _tab(tab)
    if rules.activity.live_on(_sid(session_id), tab):
        raise ApiError(409, "BUSY", MSG_BUSY)
    try:
        return _info(browser.input(_sid(session_id), tab, {"kind": body.kind, "x": body.x, "y": body.y, "text": body.text,
                                                            "key": body.key, "dy": body.dy}))
    except services.BrowserError as e:
        raise _fail(e) from None


class NavBody(CamelModel):
    action: str | None = None


@browser_router.post("/{session_id:uuid}/t/{tab}/nav")
def nav(session_id: uuid.UUID, tab: str, body: NavBody, me: CurrentUser = Depends(current_user),
        db: Session = Depends(get_db)) -> dict[str, Any]:
    browser = _guard(db, me, session_id)
    _tab(tab)
    if body.action not in ("back", "forward", "reload"):
        raise ApiError(400, "BAD", "只能后退、前进、刷新")
    if rules.activity.live_on(_sid(session_id), tab):
        raise ApiError(409, "BUSY", MSG_BUSY)
    try:
        return _info(browser.act(_sid(session_id), tab, body.action, None, None, None, False))
    except services.BrowserError as e:
        raise _fail(e) from None


@browser_router.get("/{session_id:uuid}/t/{tab}/shot")
def shot(session_id: uuid.UUID, tab: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    browser = _guard(db, me, session_id)
    r = browser.shot_rev(_sid(session_id), _tab(tab))
    if r is None:
        raise ApiError.not_found("NOT_FOUND", "这个网页已经关了")
    return Response(content=r[0], media_type="image/jpeg", headers={"X-Rev": str(r[1]), "Cache-Control": "no-store"})


@browser_router.delete("/{session_id:uuid}/t/{tab}", status_code=204)
def close_tab(session_id: uuid.UUID, tab: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    browser = _guard(db, me, session_id)
    try:
        browser.close_tab(_sid(session_id), _tab(tab))
    except services.BrowserError:
        pass                                       # 已经关了
    return Response(status_code=204)


@browser_router.post("/{session_id:uuid}/t/{tab}/ticket")
def ticket(session_id: uuid.UUID, tab: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, str]:
    """实时画面的票：画面用 <img> 放，带不了登录头，先换一张 2 分钟内有效的票。"""
    browser = _guard(db, me, session_id)
    t = rules.activity.ticket(_sid(session_id), _tab(tab), str(me.id))
    for k in [k for k in _stream_bases if rules.activity.redeem(k) is None]:
        _stream_bases.pop(k, None)
    _stream_bases[t] = browser.base
    return {"url": f"/api/browser/stream?ticket={t}"}


@browser_router.post("/{session_id:uuid}/downloads/{download_id}/keep")
def keep_download(session_id: uuid.UUID, download_id: str, me: CurrentUser = Depends(current_user),
                  db: Session = Depends(get_db)) -> dict[str, Any]:
    """网页下载的文件：员工点「放进对话附件」才收进来，和自己上传的一样读出文字，助手就能读了。"""
    browser = _guard(db, me, session_id)
    try:
        from app.modules.attachments import service as attachments
    except ImportError:
        raise ApiError.not_ready("对话附件这一块还没装上，文件放不进对话") from None
    sid = _sid(session_id)
    try:
        name, data = browser.take_download(sid, download_id)
    except services.BrowserError as e:
        raise _fail(e) from None
    ext = Path(name).suffix.lower()
    if not _accepted(name):
        raise ApiError.rule("ATTACH_FORMAT", f"「{name}」这种文件放不进对话（只收 Word、Excel、PowerPoint、PDF、文本和图片）")
    mime = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docm": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsm": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
    }.get(ext)
    a = attachments.upload(db, me, name, mime, data)          # 格式、大小、个数不合规矩的在这里拦下（提交好了才返回）
    attachments.bind(db, me, session_id, [a.id])
    db.commit()
    view = attachments.view(a)
    db.rollback()
    try:
        browser.drop_download(sid, download_id)
    except services.BrowserError:
        pass                                       # 已经没了
    write_audit("browser.download.keep", user=me, target_type="qa_session", target_id=str(session_id),
                detail={"name": name, "size": len(data)})
    return view


@browser_router.delete("/{session_id:uuid}/downloads/{download_id}", status_code=204)
def drop_download(session_id: uuid.UUID, download_id: str, me: CurrentUser = Depends(current_user),
                  db: Session = Depends(get_db)) -> Response:
    browser = _guard(db, me, session_id)
    try:
        browser.drop_download(_sid(session_id), download_id)
    except services.BrowserError:
        pass                                       # 已经没了
    return Response(status_code=204)


@browser_router.post("/{session_id:uuid}/stop", status_code=204)
def stop(session_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    """「停下」：助手下一步操作网页前会看到，不再动；下一次提问时自动恢复。"""
    _guard(db, me, session_id)
    rules.activity.stop(_sid(session_id))
    rules.activity.end_all(_sid(session_id))
    return Response(status_code=204)


# ── 接到对话那块上 ───────────────────────────────────

def _on_new_turn(me: CurrentUser, session_id: uuid.UUID) -> None:
    """新的一问：上次按的「停下」作废；上一轮没来得及熄的小人（被打断的那种）也熄掉。"""
    rules.activity.resume(session_id.hex)
    rules.activity.end_all(session_id.hex)


def _on_turn_end(session_id: uuid.UUID) -> None:
    """这一轮结束（答完、喊停、出错都算）：网页上的小人都停下。"""
    rules.activity.end_all(session_id.hex)


def wire() -> bool:
    """「停下」在新的一问作废、一轮结束标签都熄掉：登记到对话那块留的两个口子上。那块没装返回 False。反复调没关系。"""
    try:
        from app.modules.chat import service as chat
    except ImportError:
        return False
    chat.register_turn_listener(_on_new_turn)
    chat.register_turn_end_listener(_on_turn_end)
    return True


def on_startup(app: Any) -> None:  # noqa: ARG001
    if not wire():
        log.warning("内置浏览器的「停下」没接到对话那块上：对话那一块没装")
