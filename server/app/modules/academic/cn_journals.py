"""「学术发现 → 期刊库 → 中国期刊」里的中文刊：化工学报、化工进展（老系统 Services/CnJournalService.cs）。

这两本刊的论文 OpenAlex 近几年一篇都没有，也没在 Crossref 登记，只能从期刊自己的官网取：
官网首页列着最新的论文，每篇论文页里有给学术搜索引擎读的 citation_* 标签（题目、作者、日期）和中文摘要。
每天取一次（后台循环到点来叫）：先读首页拿到论文链接，没存过的再一篇篇打开，中间隔 2 秒，访问时报上自己是谁。
只存题目、作者、摘要、日期、链接，不存全文，点开回官网看。存成一个文件（cn-journals/papers.json），重启不用重新取。
官网连不上或者改版取不到时记下原因，页面上照实说，已经取到的照旧显示。
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.modules.documents.storage import get_storage
from app.modules.lit_tasks.bg import BackgroundLoop
from app.tools import outbound

log = logging.getLogger("rtqen.academic.cn")


@dataclass(frozen=True)
class Site:
    id: str
    name: str
    home: str
    host: str


SITES: tuple[Site, ...] = (
    Site("hgxb", "化工学报", "https://www.hgxb.com.cn/zh/home/", "www.hgxb.com.cn"),
    Site("hgjz", "化工进展", "https://www.hgjz.com.cn/zh/home/", "www.hgjz.com.cn"),
)

KEY = "cn-journals/papers.json"
MAX_NEW_PER_RUN = 120      # 一本刊一次最多新打开这么多篇论文页
KEEP_PER_SITE = 400        # 一本刊最多留这么多篇（留新的）
EVERY = timedelta(hours=20)        # 取成了以后，隔这么久再取下一次
RETRY_AFTER = timedelta(hours=2)   # 没取成，隔这么久再试（所以一本刊一天最多试 12 次）
PAGE_GAP_SECONDS = 2.0             # 一篇一篇慢慢取，不给官网添负担
USER_AGENT = "Mozilla/5.0 (compatible; HTLAB-Literature/1.0)"

_ARTICLE_LINK = re.compile(r'href="https?://([a-z0-9.\-]+)/zh/article/doi/(10\.\d{4,9}/[^"/\s?#]+)/?"', re.IGNORECASE)
_META_TAG = re.compile(
    r'<meta\s[^>]*?name="(citation_title|citation_author|citation_date|citation_online_date|description)"[^>]*?content="([^"]*)"',
    re.IGNORECASE)
_ABSTRACT_ZH = re.compile(r'class="abstractsZh"[^>]*>(.*?)</div>', re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"\s+")
_DAY = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")

_transport: httpx.BaseTransport | None = None
_state: dict[str, Any] | None = None
_load_lock = threading.Lock()
_run_lock = threading.Lock()


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """测试用：换成假的期刊官网。"""
    global _transport
    _transport = transport


def reset() -> None:
    """测试用：忘掉内存里那份（下次从文件重新读）。"""
    global _state
    _state = None


def _clean(text: str) -> str:
    return _SPACES.sub(" ", html.unescape(text)).strip()


def id_of(doi: str) -> str:
    """按 DOI 算出来的编号：C + 12 位数字，同一篇每次算都一样。收藏、点赞用它。"""
    digest = hashlib.sha256(doi.lower().encode()).digest()
    return "C" + f"{int.from_bytes(digest[:8], 'little') % 1_000_000_000_000:012d}"


def parse(site: Site, doi: str, url: str, page: str) -> dict[str, Any] | None:
    """从论文页里读出一篇论文；没有题目的不算（多半不是论文页，或者改版了）。date 是「2026.12.24」这样，没有就是空。"""
    title = date = online = desc = None
    authors: list[str] = []
    for m in _META_TAG.finditer(page):
        value = _clean(m.group(2))
        if not value:
            continue
        name = m.group(1).lower()
        if name == "citation_title":
            title = title or value
        elif name == "citation_author":
            if len(authors) < 30:
                authors.append(value[:100])
        elif name == "citation_date":
            date = date or value
        elif name == "citation_online_date":
            online = online or value
        elif name == "description":
            desc = desc or value
    if title is None:
        return None
    m = _ABSTRACT_ZH.search(page)
    abstract = _clean(_TAG.sub(" ", m.group(1))) if m else ""
    if len(abstract) < 20:
        abstract = desc or ""
    d = _DAY.search(date or online or "")
    day = f"{d.group(1)}.{int(d.group(2)):02d}.{int(d.group(3)):02d}" if d else ""
    return {"id": id_of(doi), "site": site.id, "source": site.name, "title": title[:500], "authors": authors,
            "abstract": abstract[:2000], "date": day, "url": url, "doi": doi}


def _load() -> dict[str, Any]:
    global _state
    if _state is not None:
        return _state
    with _load_lock:
        if _state is not None:
            return _state
        loaded: dict[str, Any] = {"papers": [], "status": {}}
        storage = get_storage()
        try:
            if storage.exists(KEY):
                data = json.loads(storage.read(KEY).decode("utf-8"))
                if isinstance(data, dict):
                    loaded = {"papers": [p for p in data.get("papers") or [] if isinstance(p, dict)],
                              "status": data.get("status") if isinstance(data.get("status"), dict) else {}}
        except (ValueError, OSError):
            log.warning("中文期刊：存着的那份读不出来，当作没有，重新取", exc_info=True)
        _state = loaded
        return loaded


def papers() -> list[dict[str, Any]]:
    """取到的论文，新的在前。还没取过就是空的。"""
    return list(_load()["papers"])


def status() -> list[dict[str, Any]]:
    """每本刊上次取的情况：lastOk 上次取成的时间，lastTry 上次去取的时间，error 上次没取成的原因（取成了是 None）。"""
    saved = _load()["status"]
    return [saved.get(s.id) or {"id": s.id, "name": s.name, "lastOk": None, "lastTry": None, "error": None} for s in SITES]


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def is_due(st: dict[str, Any] | None, now: datetime) -> bool:
    tried = _when(st.get("lastTry")) if st else None
    if tried is None:
        return True
    return now - tried >= (EVERY if st.get("error") is None else RETRY_AFTER)


def _get(client: httpx.Client, url: str) -> str:
    resp = client.get(url)
    resp.raise_for_status()
    if len(resp.content) > 8_000_000:
        raise httpx.HTTPError("页面太大")
    return resp.text


def _get_home(client: httpx.Client, url: str, retry_wait: float) -> str:
    """首页偶尔会很慢，连不上就再试一次（只再试这一次）。"""
    try:
        return _get(client, url)
    except httpx.HTTPError:
        time.sleep(retry_wait)
        return _get(client, url)


def refresh_site(site: Site, *, gap: float = PAGE_GAP_SECONDS, home_retry_wait: float = 10.0) -> dict[str, Any]:
    cur = _load()
    everything = list(cur["papers"])
    mine = [p for p in everything if p.get("site") == site.id]
    known = {str(p.get("doi", "")).lower() for p in mine}
    prev = cur["status"].get(site.id)
    added: list[dict[str, Any]] = []
    error: str | None = None
    try:
        # 只连公网：官网跳到哪，每一跳都查
        with httpx.Client(transport=_transport or outbound.PublicTransport(), timeout=httpx.Timeout(30.0, connect=10.0),
                          follow_redirects=True, headers={"User-Agent": USER_AGENT}, trust_env=False) as client:
            home = _get_home(client, site.home, home_retry_wait)
            dois: list[str] = []
            for m in _ARTICLE_LINK.finditer(home):
                if m.group(1).lower() == site.host and m.group(2).lower() not in {d.lower() for d in dois}:
                    dois.append(m.group(2))
            if not dois:
                error = "官网首页上没找到论文链接，可能改版了"
            todo = [d for d in dois if d.lower() not in known][:MAX_NEW_PER_RUN]
            failed = 0
            for doi in todo:
                time.sleep(gap)
                url = f"https://{site.host}/zh/article/doi/{doi}/"
                try:
                    paper = parse(site, doi, url, _get(client, url))
                except httpx.HTTPError:
                    paper = None
                if paper is not None:
                    added.append(paper)
                else:
                    failed += 1
                # 连着都打不开就不往下试了，下次再说
                if failed >= 8 and not added:
                    break
            if error is None and todo and not added:
                error = "论文页打不开或者读不出题目，可能改版了"
    except httpx.HTTPError as e:
        error = "官网连不上（" + str(e)[:120] + "）"

    now = datetime.now(timezone.utc)
    kept = sorted(mine + added, key=lambda p: p.get("date") or "", reverse=True)[:KEEP_PER_SITE]
    merged = [p for p in everything if p.get("site") != site.id] + kept
    merged.sort(key=lambda p: p.get("id") or "")
    merged.sort(key=lambda p: p.get("date") or "", reverse=True)
    new_status = dict(cur["status"])
    new_status[site.id] = {"id": site.id, "name": site.name,
                           "lastOk": now.isoformat() if error is None else (prev or {}).get("lastOk"),
                           "lastTry": now.isoformat(), "error": error}
    state = {"papers": merged, "status": new_status}
    get_storage().save_at(KEY, json.dumps(state, ensure_ascii=False).encode("utf-8"))
    global _state
    _state = state
    if error is None:
        log.info("中文期刊：%s 新取到 %s 篇，现在共 %s 篇", site.name, len(added), len(kept))
    else:
        log.warning("中文期刊：%s 这次没取成（%s），新取到 %s 篇", site.name, error, len(added))
    return new_status[site.id]


def refresh_if_due(**kw: Any) -> bool:
    """到点了就去取：上次取成不到 20 小时的不取；上次没取成的，过 2 小时再试。返回这次有没有去取。"""
    saved = _load()["status"]
    now = datetime.now(timezone.utc)
    due = [s for s in SITES if is_due(saved.get(s.id), now)]
    if not due or not _run_lock.acquire(blocking=False):
        return False
    try:
        for site in due:
            refresh_site(site, **kw)
        return True
    finally:
        _run_lock.release()


def note(count: int) -> str:
    """「中国期刊」顶上那句话：化工学报、化工进展从哪来、多久取一次；哪本这次没取成也照实说。count 是现在存着多少篇。"""
    names = "、".join(s.name for s in SITES)
    bad = [s for s in status() if s.get("error")]
    if count == 0:
        why = bad[0]["error"] if bad else "每天取一次，刚更新完系统要等几分钟"
        return f"{names}的论文还没从期刊官网取到（{why}），先显示在中国出版的其它期刊。"
    text = f"{names}每天从期刊官网取一次新论文，点开回官网看全文。"
    for s in bad:
        ok = _when(s.get("lastOk"))
        since = f"{ok.astimezone(timezone(timedelta(hours=8))).month}月{ok.astimezone(timezone(timedelta(hours=8))).day}日" if ok else "之前"
        text += f"{s['name']}这次没取成（{s['error']}），显示的是{since}取到的。"
    return text


async def _tick() -> bool:
    import asyncio

    await asyncio.to_thread(refresh_if_due)
    return False


# 每半小时看一眼到没到点；启动后先等 3 分钟
worker = BackgroundLoop("cn-journals", _tick, interval=1800.0, first_delay=180.0)
