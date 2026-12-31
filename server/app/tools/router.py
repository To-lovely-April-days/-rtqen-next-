"""工具这块自己要给界面的两组接口（``app.main`` 发现这里的 ``routers`` 就挂上）。

1. ``/api/browser/{对话编号}/…``：右边网页面板「可操作」（照搬老系统 BrowserController）——服务器上那个浏览器的画面、标签、
   谁在操作；员工在画面上点和打字、后退前进刷新、「停下」、把网页下载的文件放进对话附件。
   只有这条对话的主人能用，而且要有「内置浏览器」工具的权限（后台助手工具里的开关和角色）。
2. ``/api/ppt-templates``：PPT 模板的清单和封面（只读）。老系统后台的上传、导入、停用、重新分析、删除没有搬
   （那一套要逐份分析模板、转缩略图，这一版做 PPT 走「自由设计」和三套自带主题，外来模板按 ``ppt.template_dir`` 目录里的
   ``templates.json`` 认），这几个接口明说没接上，不装作办成了。

等浏览器容器回话的时候不占着数据库连接：先把人、权限、对话核对完就把连接还回去（``_guard`` 最后的 ``db.rollback()``）。
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.tools import base, files, ppt, services
from app.tools import browser_rules as rules

log = logging.getLogger("rtqen.tools")

browser_router = APIRouter(prefix="/api/browser")
ppt_router = APIRouter(prefix="/api/ppt-templates")
routers = [browser_router, ppt_router]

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


def _on_answered(db: Session, me: CurrentUser, message: Any, info: Any) -> None:
    """这一轮答完：网页上的小人都停下。"""
    sid = getattr(message, "session_id", None)
    if isinstance(sid, uuid.UUID):
        rules.activity.end_all(sid.hex)


def wire() -> bool:
    """「停下」在新的一问作废、一轮答完标签都熄掉：登记到对话那块留的两个口子上。那块没装返回 False。反复调没关系。"""
    try:
        from app.modules.chat import service as chat
    except ImportError:
        return False
    chat.register_turn_listener(_on_new_turn)
    chat.register_answer_listener(_on_answered)
    return True


def on_startup(app: Any) -> None:  # noqa: ARG001
    if not wire():
        log.warning("内置浏览器的「停下」没接到对话那块上：对话那一块没装")


# ── PPT 模板（只读）──────────────────────────────────

LICENSES = ["CC BY 4.0", "CC BY-SA 4.0", "CC0", "MIT", "Apache-2.0", "公司自有"]
TYPE_LABELS = {"cover": "封面", "section": "过渡页", "toc": "目录", "list": "要点", "items": "几栏",
               "num": "大数字", "table": "表格", "img": "图文", "end": "结尾"}
MSG_NOT_PORTED = ("这一版没有接上后台管理 PPT 模板（上传、导入、停用、重新分析、删除）。"
                  "外来模板放在服务器的模板目录里、登记在 templates.json 中就能用；助手做 PPT 默认走「自由设计」。")


def _tags(t: ppt.Template) -> list[str]:
    return [x for x in (s.strip() for s in t.tags.split(",")) if x]


def _listed(db: Session) -> dict[str, dict[str, Any]]:
    """模板目录里 templates.json 登记的那些（键是和 ``ppt.templates`` 一样算出来的编号）：页数、封面图在哪。"""
    folder = Path(runtime_config.get_str(db, ppt.CONFIG_TEMPLATE_DIR, ppt.DEFAULT_TEMPLATE_DIR).strip() or ppt.DEFAULT_TEMPLATE_DIR)
    try:
        import json

        rows = json.loads((folder / "templates.json").read_text(encoding="utf-8")).get("templates") or []
    except (OSError, ValueError, AttributeError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        cover: Path | None = None
        if isinstance(r.get("preview"), str) and r["preview"]:
            # 只认模板目录的 previews 文件夹里的图，名字里带路径的一律只取文件名
            p = folder / "previews" / Path(r["preview"]).name
            cover = p if p.is_file() else None
        out[ppt._tid(str(r["id"]))] = {"slides": r["slides"] if isinstance(r.get("slides"), int) else 0, "cover": cover}
    return out


def _rows(db: Session) -> list[dict[str, Any]]:
    extra = _listed(db)
    out = []
    for t in ppt.templates(db):
        x = extra.get(t.id, {})
        out.append({"t": t, "slides": x.get("slides", 0), "cover": x.get("cover")})
    return out


@ppt_router.get("")
def ppt_list(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """能选的模板。这个人不能让助手做 PPT（后台没开、角色不能用、外部客户）：不给选。"""
    if "pptx" not in files.file_kinds(db, me):
        return []
    return [{"id": r["t"].id, "name": r["t"].name, "tags": _tags(r["t"]), "slides": r["slides"],
             "types": list(TYPE_LABELS.values()) if r["t"].kind != "file" else [],
             "previews": 1 if r["cover"] else 0, "license": r["t"].license} for r in _rows(db)]


@ppt_router.get("/admin")
def ppt_admin(me: CurrentUser = Depends(require_permission("template.manage")), db: Session = Depends(get_db)) -> dict[str, Any]:
    items = []
    for r in _rows(db):
        t: ppt.Template = r["t"]
        size = 0
        if t.path:
            try:
                size = Path(t.path).stat().st_size
            except OSError:
                size = 0
        items.append({"id": t.id, "name": t.name, "tags": _tags(t), "builtIn": True, "enabled": True, "source": t.source,
                      "license": t.license, "credit": t.credit, "slides": r["slides"], "previews": 1 if r["cover"] else 0,
                      "size": size, "types": list(TYPE_LABELS) if t.kind != "file" else [], "status": "ready",
                      "problem": None, "createdAt": None})
    return {"items": items, "builtInTotal": len(items), "builtInMissing": 0, "licenses": LICENSES,
            "allTypes": [{"code": c, "label": label} for c, label in TYPE_LABELS.items()]}


@ppt_router.get("/{template_id:uuid}/preview/{n:int}")
def ppt_preview(template_id: uuid.UUID, n: int, me: CurrentUser = Depends(current_user),
                db: Session = Depends(get_db)) -> FileResponse:
    """缩略图：现在每套外来模板只有一张封面（第 1 页）；自由设计和自带主题没有图。"""
    cover = _listed(db).get(str(template_id), {}).get("cover") if n == 1 else None
    if cover is None:
        raise ApiError.not_found("NOT_FOUND", "没有这一页")
    media = "image/png" if cover.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(cover, media_type=media, headers={"Cache-Control": "private, max-age=86400"})


@ppt_router.post("/admin/import")
@ppt_router.post("/admin/upload")
@ppt_router.patch("/admin/{template_id:uuid}")
@ppt_router.post("/admin/{template_id:uuid}/reanalyze")
@ppt_router.delete("/admin/{template_id:uuid}")
def ppt_admin_not_ported(me: CurrentUser = Depends(require_permission("template.manage"))) -> None:
    raise ApiError.not_ready(MSG_NOT_PORTED)
