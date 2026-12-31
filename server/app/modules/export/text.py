"""回答导出成 Word / PDF 时只留正文（照搬老系统 ExportText.cs）：去掉结尾问用户的话（「如果还有问题告诉我」「要我再……吗」）、
指向界面的说明（「（上方可下载）」）；文件名用回答自己的第一个标题，没有才用提问那句话。"""
from __future__ import annotations

import re

_FOLLOW_UP = re.compile(r"告诉我|跟我说|直接说|需要我|要不要|要我|我可以|我再|我来帮|如果(?:你|您)?(?:还|需要|想|要|有|觉得)"
                        r"|如需|如有|随时|欢迎|还有什么|有问题")
_UI_REF = re.compile(r"[（(][^（）()\n]{0,14}(?:上方|下方|上面|下面|卡片|点击|右侧|左侧)[^（）()\n]{0,14}[）)]")
_RULE = re.compile(r"-{3,}|\*{3,}|_{3,}")
_HEADING = re.compile(r"#{1,3}\s+(.+)")


def is_follow_up(paragraph: str) -> bool:
    """是不是对用户说的收尾话：不长、不是表格或标题，带「告诉我」「要不要」「如果你还……」这类说法。"""
    p = paragraph.strip()
    if not p or len(p) > 200 or "|" in p or p.startswith("#"):
        return False
    return _FOLLOW_UP.search(p) is not None


def clean(markdown: str | None) -> str:
    text = _UI_REF.sub("", (markdown or "").replace("\r\n", "\n"))
    paras = [p.rstrip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    # 从结尾往前去掉问用户的话、分隔线；正文至少留一段
    while len(paras) > 1 and (is_follow_up(paras[-1]) or _RULE.fullmatch(paras[-1].strip())):
        paras.pop()
    return "\n\n".join(paras)


def heading(markdown: str | None) -> str | None:
    """回答开头就是标题（# …）的，返回它；没有返回 None。"""
    first = next((x.strip() for x in (markdown or "").replace("\r\n", "\n").split("\n") if x.strip()), "")
    m = _HEADING.fullmatch(first)
    return (m.group(1).strip().rstrip("#").strip() or None) if m else None


def file_title(title: str | None, markdown: str) -> str:
    """文件名（不带后缀）：文件名里不许有的字去掉，最长 60 个字。"""
    t = heading(markdown) or (title or "").strip() or "助手回答"
    t = "".join(ch for ch in t[:60] if ch not in '\\/:*?"<>|' and ch.isprintable()).strip(" .")
    return t or "助手回答"
