"""给预览面板抓网页、代取图片和网站图标（老系统 WebFetcher 的 FetchRaw / FetchImage / FetchFavicon）。

「只连公网」那道关就是工具那块的（``app.tools.outbound``）：网址要合规矩、连接时钉死在查过的公网地址上、
每次跳转重新查。这里只管收什么、收多大。
"""
from __future__ import annotations

import html as html_lib
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from app.tools import outbound
from app.tools.outbound import FetchError

HTML_CAP = 3 * 1024 * 1024
IMAGE_CAP = 5 * 1024 * 1024
ICON_CAP = 512 * 1024
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp"}      # SVG 不收：它能带脚本
FAVICON_SECONDS = 8.0

Picture = tuple[bytes, str]


@dataclass
class Raw:
    """取回来的原始网页：最终网址、HTML、类型、能不能被别的网站嵌入显示。``note``：读不了的原因。"""

    url: str
    html: str
    type: str
    embeddable: bool
    note: str | None = None

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""

    @property
    def is_html(self) -> bool:
        return "html" in self.type or "<html" in self.html.lower()


@contextmanager
def _get(url: str, accept: str, *, referer: bool = False, deadline: float | None = None) -> Iterator[tuple[str, httpx.Response]]:
    """打开一个公网地址，跟跳转（每一跳重新查），给出（最终网址, 还没读正文的响应）。"""
    url = (url or "").strip()
    if not outbound.is_allowed_url(url):
        raise FetchError("只能打开 http/https 的公开网页")
    fetcher = outbound.get_fetcher()
    with fetcher._client() as client:
        for _ in range(fetcher.MAX_HOPS):
            wait = 15.0
            if deadline is not None:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    raise FetchError("等了很久对方没有回应")
            target, headers, extensions = fetcher._pin(url)
            headers |= {"User-Agent": outbound.USER_AGENT, "Accept": accept, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"}
            if referer:
                u = urlsplit(url)
                headers["Referer"] = f"{u.scheme}://{u.netloc}/"
            try:
                with client.stream("GET", target, headers=headers, extensions=extensions,
                                   timeout=httpx.Timeout(min(15.0, wait), connect=min(8.0, wait))) as resp:
                    if 300 <= resp.status_code < 400 and resp.headers.get("location"):
                        url = urljoin(url, resp.headers["location"])
                        if not outbound.is_allowed_url(url):
                            raise FetchError("网页跳转到了不允许的地址")
                        continue
                    yield url, resp
                    return
            except httpx.TimeoutException as e:
                raise FetchError("网站响应太慢，超时了") from e
            except (httpx.HTTPError, httpx.InvalidURL) as e:
                raise FetchError(f"连接失败（{type(e).__name__}）") from e
            except ValueError as e:
                raise FetchError("网页给的跳转地址不对") from e
    raise FetchError("网页跳转次数太多")


def _media(resp: httpx.Response) -> str:
    return resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _too_long(resp: httpx.Response, cap: int) -> bool:
    size = resp.headers.get("content-length", "")
    return size.isdigit() and int(size) > cap


def embeddable(headers: httpx.Headers) -> bool:
    """网站让不让别的网页嵌着显示（X-Frame-Options、CSP 的 frame-ancestors）。"""
    if headers.get("x-frame-options", "").strip():
        return False
    for v in headers.get_list("content-security-policy"):
        m = re.search(r"frame-ancestors\s+([^;]+)", v, re.IGNORECASE)
        if m and m.group(1).strip() != "*":
            return False
    return True


def fetch_raw(url: str, *, deadline: float | None = None) -> Raw:
    """网页原样取回来（阅读模式用，不收 PDF）。打不开抛 FetchError。"""
    with _get(url, "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5", deadline=deadline) as (final, resp):
        embed = embeddable(resp.headers)
        if resp.status_code in (401, 403):
            return Raw(final, "", "", False, "这个网站拒绝了访问（可能要登录，或者不让程序读取）")
        if resp.status_code >= 400:
            raise FetchError(f"网站返回了 {resp.status_code}")
        media = _media(resp)
        if "pdf" in media or (media in ("application/octet-stream", "binary/octet-stream")
                              and urlsplit(final).path.lower().endswith(".pdf")):
            return Raw(final, "", media, embed, "这个链接是 PDF 文件，网页阅读模式打不开；可以让助手读，或下载后作为附件上传")
        if not ("html" in media or media.startswith("text/") or not media):
            return Raw(final, "", media, embed, f"这个链接不是网页（{media}），读不了")
        m = re.search(r"charset\s*=\s*[\"']?([\w-]+)", resp.headers.get("content-type", ""), re.IGNORECASE)
        seconds = 20.0 if deadline is None else max(0.1, deadline - time.monotonic())
        html = outbound.decode_html(outbound.read_capped(resp.iter_bytes(), HTML_CAP, seconds), m.group(1) if m else None)
        if outbound.is_block_page(html):
            return Raw(final, "", media, embed, "网站的防火墙把这次访问拦下了（回的是拦截页，不是正文），可以在新窗口打开原网页看")
        return Raw(final, html, media, embed)


def fetch_image(url: str) -> Picture | None:
    """阅读模式里的图片由服务器代取（用户电脑不一定能上外网）：只收位图，最大 5MB。取不到返回 None。"""
    try:
        with _get(url, "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8", referer=True) as (_, resp):
            media = _media(resp)
            if resp.status_code >= 300 or media not in IMAGE_TYPES or _too_long(resp, IMAGE_CAP):
                return None
            data = outbound.read_capped(resp.iter_bytes(), IMAGE_CAP)
            return (data, media) if 0 < len(data) < IMAGE_CAP else None      # 读满了 = 图比上限大，只有半张
    except FetchError:
        return None


# ── 网站图标 ─────────────────────────────────────────

_LINK_TAG = re.compile(r"<link\b[^<>]*>", re.IGNORECASE)
_HREF = re.compile(r"""\bhref\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))""", re.IGNORECASE)
_REL = re.compile(r"""\brel\s*=\s*["']?([^"'>]+)""", re.IGNORECASE)
_HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+(:\d{1,5})?")


def icon_links(html: str) -> list[str]:
    """首页里声明的图标地址：rel 里有 icon 的 link（mask-icon、SVG 跳过），普通图标排在 apple-touch-icon 前面。"""
    found: list[tuple[int, str]] = []
    for m in _LINK_TAG.finditer(html):
        tag = m.group(0)
        rel_m, href_m = _REL.search(tag), _HREF.search(tag)
        rel = rel_m.group(1).lower() if rel_m else ""
        href = next((g for g in href_m.groups() if g), "").strip() if href_m else ""
        if "icon" not in rel or "mask" in rel or not href or href.lower().startswith("data:"):
            continue
        if href.split("?")[0].lower().endswith(".svg") or "image/svg" in tag.lower():
            continue
        found.append((1 if "apple" in rel else 0, href))
    return list(dict.fromkeys(h for _, h in sorted(found, key=lambda x: x[0])))


def sniff_image(b: bytes) -> str | None:
    """按文件头认图片格式（不少网站给 ico 标错类型）；认不出返回 None。"""
    if b.startswith(b"\x89PNG"):
        return "image/png"
    if b.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if b.startswith(b"GIF8"):
        return "image/gif"
    if b.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


def _icon(url: str, deadline: float) -> Picture | None:
    try:
        with _get(url, "image/avif,image/webp,image/png,image/x-icon,image/*;q=0.8", deadline=deadline) as (_, resp):
            if resp.status_code >= 300 or _too_long(resp, ICON_CAP):
                return None
            data = outbound.read_capped(resp.iter_bytes(), ICON_CAP, max(0.1, deadline - time.monotonic()))
    except FetchError:
        return None
    kind = sniff_image(data)
    return (data, kind) if kind and len(data) < ICON_CAP else None


def fetch_favicon(host: str) -> Picture | None:
    """网站图标：先试 /favicon.ico，没有再看首页里 <link rel="icon"> 指的那个。总共最多等 8 秒。"""
    host = (host or "").strip().lower()
    if not _HOST.fullmatch(host):
        return None
    deadline = time.monotonic() + FAVICON_SECONDS
    for scheme in ("https", "http"):
        root = f"{scheme}://{host}/"
        if (ico := _icon(root + "favicon.ico", deadline)) is not None:
            return ico
        try:
            raw = fetch_raw(root, deadline=deadline)
        except FetchError:
            continue                        # https 连不上再试 http
        for href in icon_links(raw.html)[:3]:
            try:
                got = _icon(urljoin(raw.url, html_lib.unescape(href)), deadline)
            except ValueError:
                continue
            if got is not None:
                return got
        return None
    return None


class IconCache:
    """按网站记一天，没有图标的记一小时。最多记 500 个网站，满了去掉最早到期的。"""

    MAX = 500

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, Picture | None]] = {}

    def get(self, host: str) -> Picture | None:
        key = (host or "").strip().lower()
        with self._lock:
            hit = self._items.get(key)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        icon = fetch_favicon(key)
        with self._lock:
            if len(self._items) >= self.MAX and key not in self._items:
                del self._items[min(self._items, key=lambda k: self._items[k][0])]
            self._items[key] = (time.monotonic() + (3600 if icon is None else 86400), icon)
        return icon

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


icons = IconCache()
