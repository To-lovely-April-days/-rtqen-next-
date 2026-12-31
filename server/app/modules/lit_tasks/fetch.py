"""下文件（论文全文 PDF、封面图）：只连公网地址，跟着跳转一跳一跳查。

连接前查地址、钉死连查到的那个地址这两步，用的是工具那块读网页的 ``WebFetcher``（app/tools/outbound.py）里现成的；
这里只是多一个「把字节原样拿回来」的读法（那边只给读好的正文）。
"""
from __future__ import annotations

from urllib.parse import urljoin

import httpx

from app.tools import outbound
from app.tools.outbound import FetchError, WebFetcher, is_allowed_url, read_capped

USER_AGENT = "Mozilla/5.0 (compatible; HTLAB-Literature/1.0)"
MAX_PDF_BYTES = 25 * 1024 * 1024


class BinaryFetcher(WebFetcher):
    def get_bytes(self, url: str, *, cap: int, accept: str = "*/*", seconds: float = 90.0,
                  hops: int = 5) -> tuple[int, bytes, str]:
        """返回（状态码, 字节, 内容类型）。超过 cap 的只给 cap + 1 个字节（调用的人据此知道太大了）。
        网址不对、指向内网、跳转太多、连不上、正文传到一半断了：抛 FetchError。4xx / 5xx 不抛，状态码照给。"""
        url = (url or "").strip()
        if not is_allowed_url(url):
            raise FetchError("网址不对")
        with self._client() as client:
            for _ in range(hops):
                target, headers, extensions = self._pin(url)
                headers.update({"User-Agent": USER_AGENT, "Accept": accept})
                try:
                    with client.stream("GET", target, headers=headers, extensions=extensions) as resp:
                        if 300 <= resp.status_code < 400 and resp.headers.get("location"):
                            url = urljoin(url, resp.headers["location"])
                            if not is_allowed_url(url):
                                raise FetchError("跳到了不允许的地址")
                            continue
                        ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if resp.status_code >= 400:
                            return resp.status_code, b"", ctype
                        try:
                            length = int(resp.headers.get("content-length") or 0)
                        except ValueError:
                            length = 0
                        if length > cap:
                            return resp.status_code, b"\0" * (cap + 1), ctype
                        # 读正文也限时：等响应头的时限只管到收到响应头，正文传到一半对方不发了，不限时就卡在这一篇上
                        return resp.status_code, read_capped(resp.iter_bytes(), cap + 1, seconds=seconds), ctype
                except httpx.TimeoutException as e:
                    raise FetchError("等了很久对方没有回应") from e
                except httpx.HTTPError as e:
                    raise FetchError(f"连接失败（{type(e).__name__}）") from e
        raise FetchError("跳转太多次")


_fetcher: BinaryFetcher | None = None


def get_fetcher() -> BinaryFetcher:
    global _fetcher
    if _fetcher is None:
        _fetcher = BinaryFetcher()
    return _fetcher


def set_fetcher(fetcher: BinaryFetcher | None) -> None:
    """测试用：换成假的（给 None 回到默认）。"""
    global _fetcher
    _fetcher = fetcher


def is_pdf(data: bytes) -> bool:
    return len(data) > 4 and data[:4] == b"%PDF"


def image_type(data: bytes) -> str | None:
    """按文件头认图片格式；不是图片返回 None。"""
    if len(data) > 3 and data[0] == 0xFF and data[1] == 0xD8:
        return "image/jpeg"
    if len(data) > 8 and data[:4] == b"\x89PNG":
        return "image/png"
    if len(data) > 6 and data[:3] == b"GIF":
        return "image/gif"
    return None


def download_pdf(url: str) -> tuple[bytes | None, str | None]:
    """下一篇开放全文。返回（PDF 字节, 没下到的原因）。"""
    try:
        status, data, _ = get_fetcher().get_bytes(url, cap=MAX_PDF_BYTES, accept="application/pdf,*/*;q=0.5")
    except FetchError as e:
        return None, str(e)[:60]
    if status in (401, 403):
        return None, "出版社要订阅"
    if status >= 400:
        return None, f"网站回了 {status}"
    if len(data) > MAX_PDF_BYTES:
        return None, "PDF 超过 25MB"
    # 开放全文有时是出版社的网页（不是 PDF），这种只读摘要
    return (data, None) if is_pdf(data) else (None, "只有网页版，没有 PDF")


def download_image(url: str, *, min_bytes: int, max_bytes: int) -> bytes | None:
    """下一张图：只认 JPEG / PNG / GIF。出版社没有这张图时回的是一段 XML / 网页，不要。"""
    try:
        status, data, _ = get_fetcher().get_bytes(url, cap=max_bytes, accept="image/*,*/*;q=0.5", seconds=30.0)
    except FetchError:
        return None
    if status >= 400 or not (min_bytes < len(data) < max_bytes) or image_type(data) is None:
        return None
    return data


def pdf_pages_text(data: bytes, max_pages: int = 40, max_chars: int = 60000) -> tuple[str, int]:
    """PDF → 带「[第 N 页]」标记的文字和总页数。读不出来返回空字符串。"""
    import io

    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        total = len(reader.pages)
        parts = []
        for i in range(min(total, max_pages)):
            try:
                text = reader.pages[i].extract_text() or ""
            except Exception:  # noqa: BLE001 一页读不出来不耽误别的页
                text = ""
            parts.append(f"[第 {i + 1} 页]\n{text}")
        return "\n".join(parts)[:max_chars], total
    except Exception:  # noqa: BLE001 pypdf 遇到坏文件会抛各种错
        return "", 0


__all__ = ["BinaryFetcher", "FetchError", "MAX_PDF_BYTES", "download_image", "download_pdf", "get_fetcher",
           "image_type", "is_pdf", "outbound", "pdf_pages_text", "set_fetcher"]
