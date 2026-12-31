"""「在这台电脑上操作」要用的文件：助手做的文件按名字找到，交给页面存进那台电脑的「下载」文件夹。

三个来路：做好交给用户的文件（Excel、Word、PPT、PDF……，给下载地址）；代码写到 out/ 的网页、文字、代码这类文本文件
（不做成文件卡，内容留在这一轮里）；助手在 ``save`` 里直接写的一小段文本。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.modules.pc import agent, rules
from app.modules.pc.handoff import LocalFile
from app.tools import base, files
from app.tools.base import ToolContext, ToolProblem
from app.tools.models import ToolMadeFile

MAX_FILES = 5
MAX_SAVE_CHARS = 400_000
MAX_TEXT_BYTES = 2 * 1024 * 1024
TEXT_KEY = "pc_text_files"           # ctx.conv.turn.memo 里的键：小写文件名 → (文件名, 内容)


def allowed(me: CurrentUser, db: Session) -> bool:
    """这个人能不能用 use_computer（后台开着、是有 qa.internal 的内部同事）。"""
    return not base.is_customer(me) and me.has("qa.internal") and agent.enabled(db)


def keep_text(ctx: ToolContext, name: str, data: bytes) -> str | None:
    """代码写出来的文本类文件（网页、文字、代码）：能替用户操作电脑时留着，等 use_computer 按文件名取用，返回给模型看的那句话；
    这一问用不了 use_computer（不是在桌面端里说的、在试技能、没权限、后台关了）或文件太大，返回 None（照旧说没收下）。

    给 ``files.deliver_files`` 用：遇到不认识的种类时先问一声这里。"""
    body = files.turn_body(ctx) or {}
    if body.get("pc") is not True or body.get("skillTest") or len(data) > MAX_TEXT_BYTES or not allowed(ctx.me, ctx.db):
        return None
    text = data.decode("utf-8", errors="replace").lstrip("\ufeff")
    with ctx.conv.lock:
        ctx.conv.turn.memo.setdefault(TEXT_KEY, {})[name.lower()] = (name, text)
    return (f"《{name}》留着了（在服务器上，用户的电脑上还没有）。要在用户的电脑上用它（发给别人、用浏览器或别的软件打开），"
            "调用 use_computer 时把文件名写进 files，系统会先把它存到那台电脑的「下载」文件夹。")


def _find(ctx: ToolContext, name: str) -> LocalFile | None:
    """按文件名找这条对话里做出来的文件：代码刚写的文本文件，或交给用户过的文件里最新的那一份。"""
    kept = ctx.conv.turn.memo.get(TEXT_KEY, {}).get(name.lower())
    made = ctx.db.scalars(
        select(ToolMadeFile).where(ToolMadeFile.user_id == ctx.me.id, ToolMadeFile.session_id == str(ctx.session_id),
                                   func.lower(ToolMadeFile.name) == name.lower(), ToolMadeFile.url != "")
        .order_by(ToolMadeFile.created_at.desc(), ToolMadeFile.id.desc()).limit(1)).first()
    if made is not None:
        return LocalFile(made.name, url=made.url)
    return LocalFile(kept[0], text=kept[1]) if kept is not None else None


def _this_turn(ctx: ToolContext) -> list[str]:
    """这一轮回答里做出来的文件名（小写）。"""
    return [*files.files_made(ctx), *ctx.conv.turn.memo.get(TEXT_KEY, {})]


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def collect(ctx: ToolContext, task: str, args: dict[str, Any]) -> list[LocalFile]:
    """这件事要用的文件。找不到的、太长的抛 ToolProblem（话给模型看，让它改了再调）。"""
    out: list[LocalFile] = []
    missing: list[str] = []

    def take(name: str, must: bool = True) -> None:
        if not name or any(name.lower() == x.name.lower() for x in out):
            return
        found = _find(ctx, name)
        if found is not None:
            out.append(found)
        elif must and name.lower() not in (m.lower() for m in missing):
            missing.append(name)

    named = [rules.bare_file_name(str(x)) for x in _list(args.get("files")) if x is not None]
    for name in list(dict.fromkeys(n for n in named if n))[:MAX_FILES]:
        take(name)
    # task 里提到了这次做出来的文件、却没写进 files：自动带上
    low = task.lower()
    for name in _this_turn(ctx):
        if name in low:
            take(name, must=False)
    # save 里现写的
    size = 0
    for item in [x for x in _list(args.get("save")) if isinstance(x, dict)][:MAX_FILES]:
        name = rules.bare_file_name(str(item.get("name") or ""))
        text = item["text"] if isinstance(item.get("text"), str) else ""
        if not name or not text:
            continue
        size += len(text)
        if size > MAX_SAVE_CHARS:
            raise ToolProblem("save 里的内容太长了（一共最多 40 万字）。", "太长")
        out = [x for x in out if x.name.lower() != name.lower()]
        missing = [m for m in missing if m.lower() != name.lower()]
        out.append(LocalFile(name[-120:], text=text))
    # 写成 out/xxx 又找不到的，是把服务器上的工作区当成了用户的电脑
    for name in rules.workspace_files_in(task):
        take(name)
    if missing:
        raise ToolProblem(
            f"用户的电脑上没有「{'」「'.join(missing)}」：你的工作区（out/ 目录）在服务器上，那台电脑看不到，这条对话里也没有做出这个名字的文件。"
            "Excel、Word、PPT、PDF 先用 run_python 写到 out/ 里（文件名照这个写），再调用 use_computer 并把文件名写进 files；"
            "网页、文字、代码这类文本，用 save 直接给文件名和全部内容。", "找不到文件")
    return out
