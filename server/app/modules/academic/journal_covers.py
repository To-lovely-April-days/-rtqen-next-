"""「学术发现」里期刊的封面小图（老系统 Services/JournalCoverService.cs）。
Elsevier 的公开图片服务器按 ISSN 放着期刊封面缩略图（不只 Elsevier 自己的刊，AIChE Journal 这类也有，中国的 KeAi 系期刊也在）；
Springer 的刊按刊号取封面（刊号从这本刊的论文 DOI 里读出来）。ACS、Wiley、RSC 不给外面取，拿不到就由前端显示刊名缩写。
拿到的存着直接取；拿不到的记一笔，30 天内不再试。
"""
from __future__ import annotations

import logging
import re
import threading

import httpx

from app.modules.discover import covers
from app.modules.documents.storage import get_storage
from app.modules.lit_tasks import fetch, sources

log = logging.getLogger("rtqen.academic.covers")

_SOURCE_ID = re.compile(r"^S\d{2,12}$")
_ISSN = re.compile(r"^\d{4}-?\d{3}[\dXx]$")
_SPRINGER_JID = re.compile(r"10\.(?:1007|1186)/s(\d{5})-", re.IGNORECASE)
NONE_DAYS = 30
_gate = threading.BoundedSemaphore(4)


def is_source_id(source_id: str) -> bool:
    """OpenAlex 的期刊编号（S 开头一串数字）。"""
    return bool(_SOURCE_ID.match(source_id or ""))


def _springer_journal(source_id: str, mailto: str) -> str | None:
    """Springer 的刊号：取这本刊最近几篇论文的 DOI（10.1007/s12345-…），中间那五位数就是。"""
    root = sources._get_json(f"{sources.OPENALEX}/works", {
        "filter": f"primary_location.source.id:{source_id}", "per-page": 5, "select": "doi",
        "sort": "publication_date:desc", "mailto": mailto})
    for w in root.get("results") or []:
        m = _SPRINGER_JID.search(sources.s(w, "doi") or "")
        if m:
            return m.group(1)
    return None


def candidate_urls(source_id: str, mailto: str) -> list[str]:
    root = sources._get_json(f"{sources.OPENALEX}/sources/{source_id}",
                             {"select": "issn,issn_l,host_organization_name", "mailto": mailto})
    publisher = sources.s(root, "host_organization_name") or ""
    issns = [x for x in [sources.s(root, "issn_l"), *(root.get("issn") or [])] if isinstance(x, str)]
    urls: list[str] = []
    for issn in dict.fromkeys(i.replace("-", "").upper() for i in issns if _ISSN.match(i)):
        urls.append(f"https://ars.els-cdn.com/content/image/S{issn}.gif")
    if "springer" in publisher.lower() or "biomed" in publisher.lower():
        jid = _springer_journal(source_id, mailto)
        if jid:
            urls.append(f"https://media.springernature.com/w153/springer-static/cover/journal/{jid}.jpg")
    return urls


def get(source_id: str, mailto: str = "") -> bytes | None:
    if not is_source_id(source_id):
        return None
    storage = get_storage()
    key, none = f"journal-covers/{source_id}.img", f"journal-covers/{source_id}.none"
    if storage.exists(key):
        return storage.read(key)
    if covers.recently_failed(storage, none, NONE_DAYS):
        return None
    # 同一本刊同时出现在好多张卡片上，只找一次
    with covers.lock_for("journal:" + source_id):
        if storage.exists(key):
            return storage.read(key)
        with _gate:
            try:
                for url in candidate_urls(source_id, mailto):
                    img = fetch.download_image(url, min_bytes=500, max_bytes=2_000_000)
                    if img is not None:
                        storage.save_at(key, img)
                        return img
            except (httpx.HTTPError, ValueError, OSError) as e:
                # 网络不通不记，下次再试
                log.info("期刊封面：%s 没取到（%s）", source_id, e)
                return None
        covers.mark_failed(storage, none)
        return None
