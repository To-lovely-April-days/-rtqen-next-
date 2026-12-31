"""工具和「对话附件」那一块打交道的地方：读用户传的文件、把做好的文件交给用户。

对话附件由 ``app.modules.attachments`` 管，这里只认它的四个函数（那块按这个约定写）::

    api.list_for_session(db, user, session_id) -> 这条对话的附件，每个有 id、name（文件名）、mime、size
    api.read_text(db, user, attachment_id, max_chars=None) -> 解析出的文字（换页的地方有一行「【第 3 页】」，或者用 \\f 隔开；
                                                              图片、扫描件、还没读出来的抛 ApiError，话里写着为什么）
    api.read_bytes(db, user, attachment_id) -> 原件的字节
    api.save_made_file(db, user, session_id, name, data, mime) -> 存下助手做的文件（它自己提交、自己记操作记录），
                                                              返回有 id、url、name、size 的对象；不收的抛 ApiError
另有两个用得上就用、没有也行的：
    api.save_made_page(made_id, n, jpeg)       存做好的 PPT 第 n 页的预览图，文件卡上那一排图取 ``<文件地址>/pages/<n>``
    api.read_made_bytes(db, user, made_id)     读回助手之前做的文件（「接着改这张图」要用）。现在那一块还没有这个函数，
                                               这里先退一步直接用它里面的 ``service.made_of`` 找文件；它加上以后自动改用它的。

那一块没装时，要用附件的工具会告诉模型「对话附件这一块还没接上」。测试里用 ``install(假的)`` 换掉。

做好的文件怎么交（老系统 DeliverFilesAsync）：这个人能不能做这种 → 基本检查 → office 容器检查
（Excel 重算公式、转一遍 PDF）→ 过了才存起来、回答里出文件卡；没过把错在哪交给模型让它改。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.tools import made, services
from app.tools.base import ToolContext, ToolProblem, is_customer
from app.tools.models import ToolMadeFile

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
MSG_NO_ATTACHMENTS = "对话附件这一块现在用不了（还没接上），这一步做不了。在回答里如实说明。"

_api_override: Any = None


def install(api: Any) -> None:
    """换掉对话附件那一块（测试用，或者那一块想换个实现）。"""
    global _api_override
    _api_override = api


def reset() -> None:
    global _api_override
    _api_override = None


def attachments_api() -> Any | None:
    if _api_override is not None:
        return _api_override
    try:
        from app.modules.attachments import api  # 那一块和这里是分头写的，没装就当没有
    except ImportError:
        return None
    return api


def _need_api() -> Any:
    api = attachments_api()
    if api is None:
        raise ToolProblem(MSG_NO_ATTACHMENTS, "附件用不了")
    return api


def session_key(ctx: ToolContext) -> Any:
    """交给对话附件那块的对话编号：能认成 UUID 就给 UUID。"""
    try:
        return uuid.UUID(str(ctx.session_id))
    except ValueError:
        return ctx.session_id


def _field(obj: Any, *names: str) -> Any:
    for n in names:
        v = obj.get(n) if isinstance(obj, dict) else getattr(obj, n, None)
        if v is not None:
            return v
    return None


@dataclass
class Attachment:
    id: Any
    name: str
    mime: str
    size: int

    @property
    def is_image(self) -> bool:
        return self.mime.lower().startswith("image/") or is_image_name(self.name)

    @property
    def image_type(self) -> str:
        """图片的类型：浏览器给的不对（有的给 application/octet-stream）就按扩展名定。"""
        if self.mime.lower().startswith("image/"):
            return self.mime
        ext = self.name.lower().rsplit(".", 1)[-1] if "." in self.name else ""
        return {"jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif", "bmp": "image/bmp"}.get(ext, "image/png")


def is_image_name(name: str) -> bool:
    return (name or "").lower().endswith(IMAGE_EXTENSIONS)


def list_attachments(ctx: ToolContext) -> list[Attachment]:
    """这条对话里用户传的文件。那一块没装返回空。"""
    api = attachments_api()
    if api is None:
        return []
    out: list[Attachment] = []
    for a in api.list_for_session(ctx.db, ctx.me, session_key(ctx)) or []:
        name = str(_field(a, "name", "file_name", "fileName", "filename") or "")
        if not name:
            continue
        size = _field(a, "size")
        out.append(Attachment(_field(a, "id"), name, str(_field(a, "mime", "content_type", "contentType") or ""),
                              size if isinstance(size, int) else 0))
    return out


def find_attachment(items: list[Attachment], name: str) -> Attachment | None:
    """按文件名找本对话的附件：先整名（不分大小写），再按名字里的一部分，只有一个附件时就是它。"""
    name = (name or "").strip()
    low = name.lower()
    for a in items:
        if a.name.lower() == low:
            return a
    if len(name) >= 2:
        for a in items:
            if low in a.name.lower():
                return a
    return items[0] if len(items) == 1 else None


def read_text_or_why(ctx: ToolContext, att: Attachment, max_chars: int | None = None) -> tuple[str, str | None]:
    """附件的文字。读不了（图片、扫描件、还没解析好）时文字是空的，第二样是为什么。"""
    try:
        return str(_need_api().read_text(ctx.db, ctx.me, att.id, max_chars) or ""), None
    except ApiError as e:
        return "", e.message


def read_text(ctx: ToolContext, att: Attachment, max_chars: int | None = None) -> str:
    return read_text_or_why(ctx, att, max_chars)[0]


def read_bytes(ctx: ToolContext, attachment_id: Any) -> bytes:
    """附件的原件。找不到抛 ToolProblem（话给模型看）。"""
    try:
        data = _need_api().read_bytes(ctx.db, ctx.me, attachment_id)
    except ApiError as e:
        raise ToolProblem(e.message, "读不了附件") from None
    return bytes(data or b"")


def read_made_bytes(ctx: ToolContext, made_id: Any) -> bytes | None:
    """读回助手之前做的一个文件（只有本人的拿得到）。拿不到（过了保留期、不是本人的、那一块不支持）返回 None。"""
    api = attachments_api()
    if api is None:
        return None
    try:
        reader = getattr(api, "read_made_bytes", None)
        if callable(reader):
            return bytes(reader(ctx.db, ctx.me, made_id) or b"") or None
        # 那一块还没给这个函数：直接找它存的那一行（它自己核对是不是本人的、过没过期）
        from app.modules.attachments import service

        row = service.require_made(ctx.db, ctx.me, uuid.UUID(str(made_id)))
        return bytes(service.storage().read(row.file_key or "")) or None
    except Exception:  # noqa: BLE001 拿不到就当没有
        return None


# ── 附件切成一段段 ───────────────────────────────────

@dataclass
class Piece:
    source_id: Any
    file_name: str
    seq: int
    page: int | None
    text: str


_PARA = re.compile(r"\n\s*\n")
_PAGE_LINE = re.compile(r"^【第\s*(\d+)\s*页】\s*$", re.MULTILINE)


def _pages(text: str) -> list[tuple[int | None, str]]:
    """按页分开：认「【第 3 页】」这样单独一行的换页记号，或者 \\f。都没有就是不分页的一整份。"""
    marks = list(_PAGE_LINE.finditer(text))
    if marks:
        out: list[tuple[int | None, str]] = []
        if text[:marks[0].start()].strip():
            out.append((None, text[:marks[0].start()]))
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
            out.append((int(m.group(1)), text[m.end():end]))
        return out
    parts = text.split("\f")
    if len(parts) > 1:
        return [(i, p) for i, p in enumerate(parts, start=1)]
    return [(None, text)]


def pieces_of(att: Attachment, text: str, size: int = 900) -> list[Piece]:
    """把一个附件的文字切成一段段（按页分；一段不超过 size 字，尽量在空行处断）。"""
    out: list[Piece] = []
    for page_no, page in _pages(text):
        paged = page_no is not None
        buf = ""
        for para in _PARA.split(page.replace("\r\n", "\n")):
            para = para.strip()
            if not para:
                continue
            while len(para) > size:                    # 一段就超长的硬切
                if buf:
                    out.append(Piece(att.id, att.name, len(out), page_no if paged else None, buf))
                    buf = ""
                out.append(Piece(att.id, att.name, len(out), page_no if paged else None, para[:size]))
                para = para[size:]
            if buf and len(buf) + len(para) + 1 > size:
                out.append(Piece(att.id, att.name, len(out), page_no if paged else None, buf))
                buf = ""
            buf = f"{buf}\n{para}" if buf else para
        if buf:
            out.append(Piece(att.id, att.name, len(out), page_no if paged else None, buf))
    return out


_NOISE = re.compile(r"[\s\W_]+", re.UNICODE)
_STOP = {"这份", "份文", "文件", "件里", "里面", "一下", "什么", "多少", "有没", "没有", "是否", "请问", "帮我", "看看", "这个", "那个", "上传", "附件"}


def _grams(text: str) -> set[str]:
    """二字片段（中文按字、英文数字按小写）。问句里的「这份」「文件」「一下」这类虚词片段不算。"""
    out: set[str] = set()
    for part in _NOISE.sub(" ", (text or "").lower()).split():
        for i in range(len(part) - 1):
            out.add(part[i:i + 2])
    return out - _STOP


def pick_pieces(pieces: list[Piece], question: str, take: int = 4) -> list[Piece]:
    """从附件里挑和问题最相关的几块（老系统 AttachmentRanker）：按「问题与分块共有的二字片段数」打分；
    问题很笼统谁都打不出分时，取文件开头几块（多个文件轮流取）。"""
    if not pieces:
        return []
    grams = _grams(question)
    scored = [(len(_grams(p.text) & grams) if grams else 0, i, p) for i, p in enumerate(pieces)]
    if all(s == 0 for s, _, _ in scored):
        per_file: dict[Any, list[Piece]] = {}
        for p in pieces:
            per_file.setdefault(p.source_id, []).append(p)
        ranked: list[tuple[int, int, Piece]] = []
        order = 0
        for group in per_file.values():
            for k, p in enumerate(sorted(group, key=lambda x: x.seq)):
                ranked.append((k, order, p))
                order += 1
        ranked.sort(key=lambda x: (x[0], x[1]))
        return [p for _, _, p in ranked[:take]]
    hits = sorted((x for x in scored if x[0] > 0), key=lambda x: (-x[0], x[1]))
    return [p for _, _, p in hits[:take]]


# ── 这个人能做哪几种文件 ─────────────────────────────

def file_kinds(db: Session, me: CurrentUser) -> set[str]:
    """后台开着、这个人的角色能用的文件种类（老系统 FileKindsAsync）。外部客户一种都不给；默认只开 Excel 和 Word。"""
    kinds: set[str] = set()
    if is_customer(me):
        return kinds
    for k in made.KINDS:
        on = runtime_config.get_str(db, f"assistant.file.{k}", "on" if k in ("xlsx", "docx") else "off").strip().lower()
        if on not in ("on", "true"):
            continue
        roles = [r.strip().lower() for r in runtime_config.get_str(db, f"assistant.file.{k}.roles", "").split(",") if r.strip()]
        if not roles or me.role_code.lower() in roles:
            kinds.add(k)
    return kinds


# ── 做好的文件存起来 ─────────────────────────────────

@dataclass
class Saved:
    id: str
    url: str
    name: str
    size: int

    @property
    def draft(self) -> str:
        """文件卡的编号。"""
        return "f" + re.sub(r"[^0-9A-Za-z]", "", self.id)


def save_made(ctx: ToolContext, name: str, data: bytes, kind: str, info: Any = None, *, record: bool = True) -> Saved:
    """把工具做的一个文件交给对话附件那块存起来，并在工具这边记一笔（``record=False`` 不记）。

    那一块存好就提交、自己记「做了文件」的操作记录。它不收（不是这种文件、太大、对话不是本人的）抛 ToolProblem。
    """
    api = _need_api()
    mime = made.MIME.get(kind, "application/octet-stream")
    try:
        r = api.save_made_file(ctx.db, ctx.me, session_key(ctx), name, data, mime)
    except ApiError as e:
        raise ToolProblem(e.message, "没存上") from None
    saved = Saved(str(_field(r, "id") or ""), str(_field(r, "url") or ""), str(_field(r, "name") or name),
                  _field(r, "size") if isinstance(_field(r, "size"), int) else len(data))
    if record:
        ctx.db.add(ToolMadeFile(user_id=ctx.me.id, session_id=str(ctx.session_id), file_id=saved.id, name=saved.name,
                                kind=kind, url=saved.url, size=saved.size, info=info))
        ctx.db.flush()
    return saved


def save_page_images(ctx: ToolContext, saved: Saved, pages: list[bytes]) -> list[str]:
    """做好的 PPT 每页的预览图存起来，返回文件卡上那一排图的地址。那一块不支持就没有预览（只能下载）。"""
    api = attachments_api()
    writer = getattr(api, "save_made_page", None) if api is not None else None
    if not callable(writer):
        return []
    shots: list[str] = []
    for n, jpeg in enumerate(pages, start=1):
        try:
            writer(saved.id, n, jpeg)
        except Exception:  # noqa: BLE001 这一页存不上，后面的也不存了（预览要连着）
            break
        shots.append(f"{saved.url}/pages/{n}")
    return shots


def made_before(ctx: ToolContext, kind: str, limit: int = 40) -> list[ToolMadeFile]:
    """这条对话里这个人之前做出来的这种文件，新的在前。"""
    return list(ctx.db.scalars(
        select(ToolMadeFile).where(ToolMadeFile.user_id == ctx.me.id, ToolMadeFile.session_id == str(ctx.session_id),
                                   ToolMadeFile.kind == kind)
        .order_by(ToolMadeFile.created_at.desc(), ToolMadeFile.id.desc()).limit(limit)))


def audit_made(ctx: ToolContext, action: str, target_id: str, detail: dict[str, Any]) -> None:
    """记一笔操作记录。它单独开连接写，所以先把这次调用里写过的提交掉。"""
    ctx.db.commit()
    write_audit(action, user=ctx.me, target_type="made_file", target_id=target_id, detail=detail)


def files_made(ctx: ToolContext) -> dict[str, dict[str, Any]]:
    """这一轮回答里已经交出去的文件：小写文件名 → {count 第几版, draft 文件卡编号}。"""
    return ctx.conv.turn.memo.setdefault("files_made", {})


def file_fails(ctx: ToolContext) -> dict[str, int]:
    """这一轮回答里每种文件检查没过的次数。"""
    return ctx.conv.turn.memo.setdefault("file_fails", {})


def deliver_files(ctx: ToolContext, result: services.RunResult) -> tuple[str, list[str], list[str], list[dict[str, Any]]]:
    """代码写到 out/ 的文件：检查过了才交给用户。返回（给模型的话，交出去的文件名，没过的文件名，文件卡）。"""
    text: list[str] = [f"没收下的文件：{s}" for s in result.skipped]
    done: list[str] = []
    failed: list[str] = []
    cards: list[dict[str, Any]] = []
    if not result.files:
        return _lines(text), done, failed, cards
    kinds = file_kinds(ctx.db, ctx.me)
    fails = file_fails(ctx)
    seen = files_made(ctx)
    for f in result.files:
        kind = made.kind_of(f.name)
        if kind is None:
            text.append(f"没收下的文件：{f.name}（只收 xlsx、docx、pptx、pdf、csv）")
            continue
        if not made.is_cad(kind) and made.switch_of(kind) not in kinds:
            text.append(f"《{f.name}》没有交给用户：{made.label(kind)} 文件现在不能做（后台没开，或这个人的角色不能用）。请在回答里直接给内容。")
            failed.append(f.name)
            continue
        data = f.data
        problems = made.basic_problems(data, kind)
        info: dict[str, Any] | None = None
        full = False
        if not problems and kind != "csv" and not made.is_cad(kind):
            chk = services.office_check(ctx.db, f.name, data)
            if chk is not None:
                full, info = True, chk.info
                problems.extend(chk.problems)
                # Excel 排版（字被截断、挤在一起）：还有重做次数就让助手改了再交；最后一次照样交，回答里说明
                layout = made.layout_issues(info) if not problems else []
                if layout:
                    if made.fix_layout_first(fails.get(kind, 0)):
                        problems.append(made.LAYOUT_HINT)
                        problems.extend(layout)
                    else:
                        text.append(f"《{f.name}》还有 {len(layout)} 处字可能显示不全（{'；'.join(layout[:3])}），回答里提醒用户打开后调一下列宽。")
                # Excel 交重算过的那一版：公式带上计算结果，手机、微信里预览才不是空白
                if chk.ok and chk.recalculated and not made.basic_problems(chk.recalculated, kind):
                    data = chk.recalculated
        name = f.name[:200]
        if problems:
            n = fails[kind] = fails.get(kind, 0) + 1
            text.append(made.for_model_after_fail(f.name, problems, n))
            failed.append(f.name)
            continue
        # 同名的文件：新的一版换掉上一版，回答里只留一张文件卡。一次回答里最多收 MAX_VERSIONS 版（兜底）
        prior = seen.get(name.lower()) or {}
        if int(prior.get("count") or 0) >= made.MAX_VERSIONS:
            text.append(f"《{name}》这次回答里已经做了 {made.MAX_VERSIONS} 版，这一版没有收下（用户看到的是上一版）。改了这么多版还不对，再重做也一样："
                        "还没解决的在回答里如实写出来。现在直接写回答。")
            continue
        try:
            saved = save_made(ctx, name, data, kind, info)
        except ToolProblem:
            text.append(f"《{name}》做好了，但没能交给用户：存文件的地方现在用不了。在回答里如实说明，并直接给出内容。")
            failed.append(f.name)
            continue
        replaces, version = made.new_version(seen, name)
        line = made.detail(kind, info, full)
        cards.append({"kind": "file", "title": saved.name, "url": saved.url, "detail": line, "ok": True,
                      "draft": saved.draft, "replaces": replaces})
        seen[name.lower()] = {"count": version, "draft": saved.draft}
        text.append(f"《{saved.name}》已做好并检查通过（{line}），用户可以在文件卡上预览、下载。回答里简单说明做了什么、关键数字是多少，不要再把整个文件内容贴一遍。")
        if replaces is not None:
            text.append(f"（这是《{saved.name}》改过的一版，已经换掉上一版。这个文件这次不能再重做了，直接写回答。）")
        done.append(saved.name)
    return _lines(text), done, failed, cards


def _lines(parts: list[str]) -> str:
    return "".join(p + "\n" for p in parts)


# ── 这一问 ───────────────────────────────────────────

def turn_body(ctx: ToolContext) -> dict[str, Any] | None:
    """这条对话正在答的这一问带的设置（请求体原样）。对话那块没装、或者没有在答，返回 None。"""
    try:
        from app.modules.chat.turns import turn_context
    except ImportError:
        return None
    try:
        return turn_context(ctx.session_id)
    except Exception:  # noqa: BLE001 取不到就当没有，不耽误工具干活
        return None


def question_of(ctx: ToolContext) -> str:
    """用户这一问的原话（工具没给查询词时拿它当查询词）。取不到给空串。"""
    body = turn_body(ctx) or {}
    return str(body.get("question") or "").strip()
