"""网页阅读模式：从 HTML 里找出正文那一块，拆成标题、段落、列表、表格、图片、代码几种块（照搬老系统 WebReader.cs）。

脚本、样式、导航、页脚、表单、广告位都去掉；输出的是纯数据（不是 HTML），前端按块排版，不会执行网页里的任何东西。

和老代码不一样的一处：找「一对标签之间」不用一条正则从头扫到尾。网页是外人写的，几十万个没有收尾的标签会让
那种正则算上几小时，而 Python 的正则算的时候整个后端都停着。这里每种标签找不到收尾就记下来，不再找第二遍。
"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit


@dataclass
class Block:
    type: str
    text: str | None = None
    level: int | None = None
    rows: list[list[str]] | None = None
    src: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Article:
    title: str
    site: str | None = None
    published: str | None = None
    blocks: list[Block] = field(default_factory=list)


_I = re.IGNORECASE
_DROP = re.compile(r"<(script|style|noscript|svg|template|iframe|object|embed|canvas|form|button|select|textarea|video|audio)\b[^<>]*>", _I)
_DROP_CHROME = re.compile(r"<(nav|footer|aside)\b[^<>]*>", _I)
_TITLE = re.compile(r"<(title)\b[^<>]*>", _I)
_LINK = re.compile(r"<(a)\b[^<>]*>", _I)
_META = re.compile(r"<meta\b[^<>]*>", _I)
_ATTR = re.compile(r"""(?<![\w:-])([\w:-]++)\s*+=\s*+(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
_TOKEN = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b([^<>]*)>")
_OPEN = re.compile(r"<(article|main|div|section|td)\b([^<>]*)>", _I)
_BODY = re.compile(r"<body\b[^<>]*>", _I)
_PARA = re.compile(r"<p\b", _I)
_GOOD = re.compile(r"article|content|post|entry|main|detail|text|body|news|story|正文", _I)
_BAD = re.compile(r"comment|footer|sidebar|side-bar|nav|menu|related|recommend|share|social|banner|advert|\bads?\b|breadcrumb"
                  r"|toolbar|login|popup|modal|cookie", _I)
_HIDDEN = re.compile(r"display\s*:\s*none|aria-hidden\s*=\s*[\"']?true|(?:^|\s)hidden(?:\s|$|=)", _I)
_ANY_TAG = re.compile(r"<[^<>]+>")
_SPACE = re.compile("[ \t\r\n\f\v\u00a0\u3000]+")
_VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "col", "area"}
_BLOCK_TAGS = {"p", "div", "section", "article", "main", "br", "hr", "li", "ul", "ol", "dl", "dt", "dd", "blockquote", "figure",
               "figcaption", "header", "h1", "h2", "h3", "h4", "h5", "h6", "center"}
_IMG_SRC = ("data-src", "data-original", "data-actualsrc", "data-lazy-src", "src")
MAX_BLOCKS = 800


def _clean(s: str) -> str:
    return _SPACE.sub(" ", s).strip()


def _plain(html: str, gap: str = " ") -> str:
    return _clean(html_lib.unescape(_ANY_TAG.sub(gap, html)))


def _pairs(s: str, opening: re.Pattern[str]) -> list[tuple[int, int, int, int]]:
    """一对对标签（不管嵌套，遇到第一个收尾就算）：开头、里面从哪到哪、收尾后面。"""
    out: list[tuple[int, int, int, int]] = []
    closers: dict[str, re.Pattern[str] | None] = {}       # None = 后面再也没有这种收尾了
    pos = 0
    while (m := opening.search(s, pos)) is not None:
        tag = m.group(1).lower()
        if tag not in closers:
            closers[tag] = re.compile(rf"</{tag}\s*+>", _I)
        closer = closers[tag]
        c = closer.search(s, m.end()) if closer is not None else None
        if c is None:
            closers[tag] = None
            pos = m.end()
            continue
        out.append((m.start(), m.end(), c.start(), c.end()))
        pos = c.end()
    return out


def _cut(s: str, opening: re.Pattern[str]) -> str:
    """把这些标签连里面的东西一起去掉。"""
    out: list[str] = []
    last = 0
    for start, _, _, end in _pairs(s, opening):
        out += [s[last:start], " "]
        last = end
    out.append(s[last:])
    return "".join(out)


def _cut_comments(s: str) -> str:
    out: list[str] = []
    last = 0
    while (i := s.find("<!--", last)) >= 0:
        j = s.find("-->", i + 4)
        if j < 0:
            break
        out += [s[last:i], " "]
        last = j + 3
    out.append(s[last:])
    return "".join(out)


def _attrs(tag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR.finditer(tag):
        value = next((g for g in m.groups()[1:] if g is not None), "")
        out.setdefault(m.group(1).lower(), value)
    return out


def _element(s: str, start: int, tag: str) -> str:
    """从开始标签往后找到配对的结束标签（同名标签计数）。"""
    depth = 0
    for m in re.compile(rf"<(/?){tag}\b[^<>]*>", _I).finditer(s, start):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            return s[start:m.end()]
    return s[start:]


def _pick_main(s: str) -> str:
    """正文块：article / main，或 class、id 像正文的 div / section 里文字最多的那个；都不像就用 body。"""
    best: str | None = None
    best_score = 0.0
    tried = 0
    for m in _OPEN.finditer(s):
        tag = m.group(1).lower()
        attrs = _attrs(m.group(2))
        hint = f"{attrs.get('class', '')} {attrs.get('id', '')} {attrs.get('itemprop', '')}"
        semantic = tag in ("article", "main")
        if not semantic and not _GOOD.search(hint):
            continue
        if _BAD.search(hint):
            continue
        tried += 1
        if tried > 60:
            break
        el = _element(s, m.start(), tag)
        size = len(_plain(el))
        if size < 140:
            continue
        # 链接文字占比高的是导航列表，降分
        link_text = sum(len(_plain(el[a:b])) for _, a, b, _ in _pairs(el, _LINK))
        score = size * (1 - min(0.9, link_text / max(1, size))) + len(_PARA.findall(el)) * 40 + (200 if semantic else 0)
        if score > best_score:
            best, best_score = el, score
    if best is not None:
        return best
    b = _BODY.search(s)
    return _element(s, b.start(), "body") if b else s


def _small(value: str | None) -> bool:
    """写明了宽或高、又很小的：1×1 的跟踪像素、小图标。"""
    v = (value or "").strip()
    return v.isascii() and v.isdigit() and len(v) < 10 and int(v) < 48


def _blocks(html: str, base_url: str) -> list[Block]:
    out: list[Block] = []
    text: list[str] = []
    kind, level = "p", 0
    table: list[list[str]] | None = None
    row: list[str] | None = None
    cell: list[str] | None = None
    table_depth = 0
    pre = 0
    pre_text: list[str] = []
    skip = 0
    skip_tag = ""

    def flush() -> None:
        nonlocal kind
        t = _clean(html_lib.unescape("".join(text)))
        text.clear()
        if t:
            if kind == "heading":
                out.append(Block("heading", t, max(1, min(4, level))))
            elif kind in ("li", "quote"):
                out.append(Block(kind, t))
            elif len(t) > 1:
                out.append(Block("p", t))
        kind = "p"

    last = 0
    for m in _TOKEN.finditer(html):
        between = html[last:m.start()]
        last = m.end()
        if skip == 0:
            (pre_text if pre > 0 else cell if cell is not None else text).append(between)
        close = bool(m.group(1))
        tag = m.group(2).lower()
        attrs = m.group(3)
        self_closed = attrs.rstrip().endswith("/")

        # 看不见的块（display:none、aria-hidden）整个跳过
        if skip > 0:
            if tag == skip_tag:
                skip += -1 if close else 0 if self_closed else 1
            continue
        if not close and tag not in _VOID and not self_closed and _HIDDEN.search(attrs):
            skip, skip_tag = 1, tag
            continue

        if tag == "pre":
            if not close:
                flush()
                pre += 1
            elif pre > 0:
                pre -= 1
                if pre == 0:
                    code = html_lib.unescape(_ANY_TAG.sub("", "".join(pre_text))).strip("\r\n")
                    pre_text.clear()
                    if code.strip():
                        out.append(Block("code", code[:8000]))
            continue
        if pre > 0:
            if tag == "br":
                pre_text.append("\n")
            continue

        if tag == "table":
            if not close:
                if table_depth == 0:
                    flush()
                    table = []
                table_depth += 1
            elif table_depth > 0:
                table_depth -= 1
                if table_depth == 0 and table is not None:
                    if row:
                        table.append(row)
                    row = cell = None
                    rows = [r for r in table if any(r)][:200]
                    if rows and all(len(r) == 1 for r in rows):
                        out.extend(Block("p", r[0]) for r in rows)        # 一行一格的排版表格当段落
                    elif rows:
                        out.append(Block("table", rows=rows))
                    table = None
            continue
        if table is not None:
            if table_depth != 1:
                continue                    # 嵌套表格里的标签不再细分
            if tag == "tr":
                if row:
                    table.append(row)
                row = None if close else []
            elif tag in ("td", "th"):
                if not close:
                    if row is None:
                        row = []
                    cell = []
                elif cell is not None:
                    if row is None:
                        row = []
                    row.append(_clean(html_lib.unescape("".join(cell)))[:300])
                    cell = None
            elif tag == "br" and cell is not None:
                cell.append(" ")
            continue

        if tag == "img" and not close:
            a = _attrs(attrs)
            src = next((a[k] for k in _IMG_SRC if a.get(k, "").strip() and not a[k].lower().startswith("data:")), None)
            if src is None or _small(a.get("width")) or _small(a.get("height")):
                continue
            try:
                full = urljoin(base_url, html_lib.unescape(src.strip()))
                ok = urlsplit(full).scheme in ("http", "https")
            except ValueError:
                ok = False
            if not ok:
                continue
            flush()
            out.append(Block("image", _clean(html_lib.unescape(a.get("alt", ""))), src=full))
            continue
        if re.fullmatch(r"h[1-6]", tag):
            flush()
            if not close:
                kind, level = "heading", int(tag[1])
            continue
        if tag in ("li", "blockquote"):
            flush()
            if not close:
                kind = "li" if tag == "li" else "quote"
            continue
        if tag in _BLOCK_TAGS:
            if kind in ("li", "quote") and tag in ("p", "div", "br"):
                text.append(" ")
            else:
                flush()
    if skip == 0:
        text.append(html[last:])
    flush()

    # 连续重复的块（轮播、移动端 / 桌面端两份）只留一个
    kept: list[Block] = []
    for b in out:
        if kept and b.type != "table" and kept[-1].type == b.type and kept[-1].text == b.text and kept[-1].src == b.src:
            continue
        kept.append(b)
        if len(kept) >= MAX_BLOCKS:
            break
    return kept


def read(html: str, base_url: str) -> Article:
    titles = _pairs(html, _TITLE)
    title = _plain(html[titles[0][1]:titles[0][2]], "") if titles else ""
    site = published = og_title = None
    for m in _META.finditer(html):
        a = _attrs(m.group(0))
        key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
        content = _clean(html_lib.unescape(a.get("content", "")))
        if not content:
            continue
        if key == "og:site_name":
            site = site or content
        elif key == "og:title":
            og_title = og_title or content
        elif key in ("article:published_time", "pubdate", "publishdate", "datepublished", "date"):
            published = published or content[:10]
    body = _cut(_pick_main(_cut(_cut_comments(html), _DROP)), _DROP_CHROME)
    blocks = _blocks(body, base_url)
    # 页面标题常带「- 网站名」，正文第一个标题跟它重复就去掉
    name = og_title or title
    if blocks and blocks[0].type == "heading" and blocks[0].text and name.startswith(blocks[0].text):
        name = blocks.pop(0).text or name
    return Article(name if name.strip() else (urlsplit(base_url).hostname or ""), site, published, blocks)


def plain_article(text: str, host: str) -> Article:
    """纯文字的网页：一行一段。"""
    lines = [x for x in (line.strip() for line in text.split("\n")) if x]
    return Article(host, blocks=[Block("p", x) for x in lines[:MAX_BLOCKS]])


def to_markdown(a: Article, url: str) -> str:
    """阅读模式的纯文字（存进资料库用）：标题、段落、列表、表格按 Markdown 写出来。"""
    out = [f"# {a.title}\n\n来源：{url}\n\n"]
    for b in a.blocks:
        if b.type == "heading":
            out.append("#" * min(6, (b.level or 2) + 1) + f" {b.text}\n\n")
        elif b.type == "li":
            out.append(f"- {b.text}\n")
        elif b.type == "quote":
            out.append(f"> {b.text}\n\n")
        elif b.type == "code":
            out.append(f"```\n{b.text}\n```\n\n")
        elif b.type == "image":
            if b.text:
                out.append(f"（图：{b.text}）\n\n")
        elif b.type == "table":
            rows = b.rows or []
            width = max((len(r) for r in rows), default=0)
            lines = ["| " + " | ".join(r[i].replace("|", "/") if i < len(r) else "" for i in range(width)) + " |" for r in rows]
            if lines:
                lines.insert(1, "| " + " | ".join(["---"] * width) + " |")
                out.append("\n".join(lines) + "\n\n")
        else:
            out.append(f"{b.text}\n\n")
    return "".join(out)
