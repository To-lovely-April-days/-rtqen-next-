"""「学术发现」用的论文库（老系统 Clients/AcademicClient.cs）：OpenAlex，免费、不用注册。
按期刊、学者、关键词拉新出的论文，找期刊、找学者。
中文期刊在 OpenAlex 里收得少（化工进展、化工学报这些近两年几乎没有），「中国期刊」按「在中国出版的期刊」算。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from app.modules.lit_tasks import sources
from app.modules.lit_tasks.sources import OPENALEX, s, short_id

WORK_FIELDS = ("id,doi,display_name,publication_date,cited_by_count,primary_location,authorships,"
               "abstract_inverted_index,language,open_access,best_oa_location")
_TAGS = re.compile(r"<[^>]+>")


def _int(obj: Any, name: str) -> int:
    v = obj.get(name) if isinstance(obj, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def abstract_of(work: dict[str, Any]) -> str:
    """摘要拼回原文（最多 900 字）。"""
    text = _TAGS.sub("", sources.abstract_of(work, limit=10**9)).strip()
    if text.lower().startswith("abstract "):
        text = text[9:]
    return text[:900] + "…" if len(text) > 900 else text


def to_paper(w: Any) -> dict[str, Any] | None:
    """一篇论文，卡片上要的东西都在这里。date 是「2026.12.15」这样。
    url 是 DOI 链接（打开是出版社的论文页，全文多半要订阅）；fullText 是开放获取的免费全文，没有就是 None。"""
    if not isinstance(w, dict):
        return None
    work_id = short_id(s(w, "id"))
    title = _TAGS.sub("", s(w, "display_name") or "").strip()
    if work_id is None or not title:
        return None
    source = source_id = None
    pl = w.get("primary_location")
    if isinstance(pl, dict) and isinstance(pl.get("source"), dict):
        source, source_id = s(pl["source"], "display_name"), short_id(s(pl["source"], "id"))
    authors: list[str] = []
    for a in w.get("authorships") or []:
        name = s(a.get("author"), "display_name") if isinstance(a, dict) else None
        if name:
            authors.append(name)
            if len(authors) == 3:
                break
    return {"workId": work_id, "title": title, "source": source, "sourceId": source_id,
            "date": (s(w, "publication_date") or "").replace("-", "."), "cited": _int(w, "cited_by_count"),
            "authors": authors, "abstract": abstract_of(w), "url": s(w, "doi") or f"https://openalex.org/{work_id}",
            "lang": s(w, "language"), "fullText": sources.full_text_url(w)}


def works(filter_: str, search: str | None, sort: str | None, page: int, per: int, mailto: str | None) -> list[dict[str, Any]]:
    """拉论文。filter_ 是 OpenAlex 的筛选串（不含类型和日期上限，这里统一加）；search 为空就不按词搜。
    sort：publication_date:desc 最新 / cited_by_count:desc 最热 / 空 = 按相关度。连不上抛 httpx.HTTPError。"""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    f = f"type:article|review,to_publication_date:{today}" + (f",{filter_}" if filter_ else "")
    root = sources._get_json(f"{OPENALEX}/works", {
        "filter": f, "per-page": per, "page": page, "select": WORK_FIELDS,
        "search": (search or "").strip() or None, "sort": sort or None, "mailto": (mailto or "").strip()})
    return [p for p in (to_paper(w) for w in root.get("results") or []) if p is not None]


def journals(q: str, cn: bool, take: int, mailto: str | None) -> list[dict[str, Any]]:
    """按名字找期刊。cn=True 只要在中国出版的，False 只要国外的。"""
    root = sources._get_json(f"{OPENALEX}/sources", {
        "search": q, "filter": "type:journal," + ("country_code:cn" if cn else "country_code:!cn"), "per-page": take,
        "select": "id,display_name,host_organization_name,country_code,works_count", "mailto": (mailto or "").strip()})
    out = []
    for x in root.get("results") or []:
        jid, name = short_id(s(x, "id")), s(x, "display_name")
        if jid and name and name.strip():
            out.append({"id": jid, "name": name, "publisher": s(x, "host_organization_name"),
                        "country": s(x, "country_code"), "works": _int(x, "works_count")})
    return out


def authors(q: str, take: int, mailto: str | None) -> list[dict[str, Any]]:
    """按名字找学者，发论文多的排前面。"""
    root = sources._get_json(f"{OPENALEX}/authors", {
        "search": q, "per-page": take, "select": "id,display_name,last_known_institutions,works_count",
        "mailto": (mailto or "").strip()})
    out = []
    for a in root.get("results") or []:
        aid, name = short_id(s(a, "id")), s(a, "display_name")
        if not aid or not name or not name.strip():
            continue
        inst = next((s(i, "display_name") for i in a.get("last_known_institutions") or [] if s(i, "display_name")), None)
        out.append({"id": aid, "name": name, "inst": inst, "works": _int(a, "works_count")})
    return out
