"""首页「为你推荐」卡片上的真实论文图（老系统 Services/PaperCoverService.cs）。按出版社找：
Elsevier 取图文摘要（没有就取图 1），Springer Nature 取图 1——这两家的图放在公开的图片服务器上，不用订阅；
别的有开放全文 PDF 的（MDPI、各大学的文库……），下 PDF，挑前几页里最大的那张插图。
做过的存着直接取；都拿不到的记一笔，七天内不再试。

和老系统不一样：老系统把 PDF 交给 office 容器挑图，挑不出就截第一页上半截；这里没有能把页面画成图的东西，
只从 PDF 里取现成的插图（pypdf + Pillow），没有插图的就算拿不到。公司资料的「第一页当封面」同理做不了（见 router）。
"""
from __future__ import annotations

import io
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from app.modules.documents.storage import FileStorage, get_storage
from app.modules.lit_tasks import fetch, sources

log = logging.getLogger("rtqen.discover.covers")

_WORK_ID = re.compile(r"^W\d{4,12}$")
_PII = re.compile(r"^S[\dX]{16}$")
_PII_IN_URL = re.compile(r"/pii/(S[\dX]{16})", re.IGNORECASE)
_SPRINGER_DOI = re.compile(r"^10\.(?:1007|1186|1038)/s(\d{5})-(\d{3})-(\d{4,6})-[\dxX]$")
NONE_DAYS = 7

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
# 同时最多下 3 篇，别把出版社压垮
_gate = threading.BoundedSemaphore(3)


def is_work_id(work_id: str) -> bool:
    """OpenAlex 的论文编号（W 开头一串数字）。"""
    return bool(_WORK_ID.match(work_id or ""))


def _doi(s: str | None) -> str:
    return re.sub(r"^https://doi\.org/", "", s or "", flags=re.IGNORECASE).strip().lower()


def likely(doi: str | None, has_pdf: bool) -> bool:
    """大概率拿得到图：Elsevier、Springer Nature 的期刊论文，或有开放 PDF 的。推荐列表里这种排前面。"""
    d = _doi(doi)
    return has_pdf or d.startswith("10.1016/") or bool(_SPRINGER_DOI.match(d))


def content_type(data: bytes) -> str | None:
    return fetch.image_type(data)


def lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def recently_failed(storage: FileStorage, none_key: str, days: int) -> bool:
    if not storage.exists(none_key):
        return False
    try:
        when = datetime.fromisoformat(storage.read(none_key).decode().strip())
    except (ValueError, UnicodeDecodeError):
        return False
    return datetime.now(timezone.utc) - when < timedelta(days=days)


def mark_failed(storage: FileStorage, none_key: str) -> None:
    storage.save_at(none_key, datetime.now(timezone.utc).isoformat().encode())


def get(work_id: str, mailto: str = "") -> bytes | None:
    if not is_work_id(work_id):
        return None
    storage = get_storage()
    key, none = f"paper-covers/{work_id}.img", f"paper-covers/{work_id}.none"
    if storage.exists(key):
        return storage.read(key)
    if recently_failed(storage, none, NONE_DAYS):
        return None
    # 同一篇同时被好几个人看到，只做一次
    with lock_for("paper:" + work_id):
        if storage.exists(key):
            return storage.read(key)
        with _gate:
            try:
                img, transient = _make(work_id, mailto)
            except (httpx.HTTPError, ValueError, fetch.FetchError, OSError) as e:
                log.info("论文封面：%s 没做成（%s）", work_id, e)
                return None            # 网络不通不记，下次再试
        if img is not None:
            storage.save_at(key, img)
            return img
        if not transient:
            mark_failed(storage, none)
        return None


def _work(work_id: str, mailto: str) -> tuple[str, list[str], list[str]]:
    """OpenAlex 里这篇的 DOI、各处的网址（找 Elsevier 的 PII 用）和开放全文 PDF 地址。
    PDF 文库（大学、预印本）的在前——出版社网站多半不让程序下。最多试 3 个。"""
    root = sources._get_json(f"{sources.OPENALEX}/works/{work_id}",
                             {"select": "doi,best_oa_location,locations", "mailto": mailto})
    doi = _doi(sources.s(root, "doi"))
    repo: list[str] = []
    other: list[str] = []
    pages: list[str] = []

    def add(loc: Any) -> None:
        if not isinstance(loc, dict):
            return
        for f in ("landing_page_url", "pdf_url"):
            if sources.s(loc, f):
                pages.append(loc[f])
        u = sources.s(loc, "pdf_url")
        if not u or u in repo or u in other:
            return
        src = loc.get("source")
        (repo if isinstance(src, dict) and src.get("type") == "repository" else other).append(u)

    add(root.get("best_oa_location"))
    for loc in root.get("locations") or []:
        add(loc)
    return doi, pages, (repo + other)[:3]


def _crossref_pii(doi: str, mailto: str) -> str | None:
    """Elsevier 的 PII（S 开头 17 位）：Crossref 的 alternative-id 里有。"""
    try:
        root = sources._get_json(f"https://api.crossref.org/works/{quote(doi, safe='')}", {"mailto": mailto})
    except httpx.HTTPError:
        return None
    ids = (root.get("message") or {}).get("alternative-id") if isinstance(root, dict) else None
    return next((v for v in ids or [] if isinstance(v, str) and _PII.match(v)), None)


def image_urls(doi: str, pages: list[str], mailto: str = "") -> list[str]:
    """出版社图片服务器上的图地址：Elsevier 图文摘要 → 图 1；Springer Nature 图 1。"""
    if doi.startswith("10.1016/"):
        pii = next((m.group(1).upper() for m in (_PII_IN_URL.search(u) for u in pages) if m), None)
        pii = pii or _crossref_pii(doi, mailto)
        return [] if pii is None else [f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}-ga1.jpg",
                                       f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}-gr1.jpg"]
    m = _SPRINGER_DOI.match(doi)
    if m:
        name = f"{m.group(1)}_{2000 + int(m.group(2))}_{int(m.group(3))}_Fig1_HTML"
        art = quote(doi, safe="")
        base = f"https://media.springernature.com/lw685/springer-static/image/art%3A{art}/MediaObjects/{name}"
        return [base + ".png", base + ".jpg"]
    return []


def figure_from_pdf(pdf: bytes, max_pages: int = 6, width: int = 560) -> bytes | None:
    """PDF 前几页里最大的那张插图，缩到 width 宽，存成 JPEG。没有像样的插图返回 None。"""
    from PIL import Image
    from pypdf import PdfReader

    best: tuple[int, Any] | None = None
    try:
        reader = PdfReader(io.BytesIO(pdf))
        for page in reader.pages[:max_pages]:
            try:
                images = list(page.images)
            except Exception:  # noqa: BLE001 这一页的图取不出来就跳过
                continue
            for im in images:
                try:
                    pic = Image.open(io.BytesIO(im.data))
                    pic.load()
                except Exception:  # noqa: BLE001
                    continue
                w, h = pic.size
                # 太小的（图标、公式）、太扁太长的（页眉条、分隔线）不要
                if w < 200 or h < 120 or not (0.3 <= w / h <= 4.0):
                    continue
                if best is None or w * h > best[0]:
                    best = (w * h, pic)
    except Exception:  # noqa: BLE001 pypdf 遇到坏文件会抛各种错
        return None
    if best is None:
        return None
    pic = best[1].convert("RGB")
    if pic.width > width:
        pic = pic.resize((width, max(1, round(pic.height * width / pic.width))))
    out = io.BytesIO()
    pic.save(out, "JPEG", quality=85)
    return out.getvalue()


def _make(work_id: str, mailto: str) -> tuple[bytes | None, bool]:
    """返回（图, 是不是「下次再试」）。"""
    doi, pages, pdfs = _work(work_id, mailto)
    # ① 出版社公开图片服务器上的图
    for url in image_urls(doi, pages, mailto):
        img = fetch.download_image(url, min_bytes=2000, max_bytes=5_000_000)
        if img is not None:
            return img, False
    # ② 开放全文 PDF 里的插图
    for url in pdfs:
        pdf, _ = fetch.download_pdf(url)
        if pdf is None:
            continue
        jpg = figure_from_pdf(pdf)
        if jpg is not None:
            return jpg, False
    return None, False
