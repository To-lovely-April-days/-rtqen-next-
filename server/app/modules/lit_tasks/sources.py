"""专利与论文检索（老系统 Clients/LiteratureClient.cs）。
论文：OpenAlex（免费、不用注册，覆盖全球大部分期刊）。
专利：欧洲专利局 OPS（免费，需在 developers.epo.org 注册拿一对密钥；含中国专利）。没配密钥就只查论文。

发出去的只有检索词（调用的人先隐去客户名、项目编号、金额）和配置里的联系邮箱、密钥。
只连公网：每次连接、每一跳跳转都过工具那块的 ``outbound.PublicTransport``，不走系统代理。
"""
from __future__ import annotations

import base64
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from app.tools import outbound

CONFIG_MAILTO = "assistant.openalex_mailto"
CONFIG_EPO_KEY = "assistant.epo_api_key"
CONFIG_EPO_SECRET = "assistant.epo_secret_api_key"

OPENALEX = "https://api.openalex.org"
EPO = "https://ops.epo.org/3.2"
USER_AGENT = "Mozilla/5.0 (compatible; HTLAB-Literature/1.0)"

_WORK_FIELDS = ("id,doi,display_name,publication_year,cited_by_count,primary_location,abstract_inverted_index,"
                "open_access,best_oa_location")

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """测试用：换成假的论文库 / 专利库。"""
    global _transport, _token, _token_expires
    _transport = transport
    _token, _token_expires = None, 0.0


def client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(transport=_transport or outbound.PublicTransport(), timeout=httpx.Timeout(timeout, connect=8.0),
                        headers={"User-Agent": USER_AGENT}, follow_redirects=True, trust_env=False)


@dataclass(frozen=True)
class Item:
    """full_text：开放获取的全文地址（PDF 或出版社全文页），没有就是 None。
    work_id：OpenAlex 的论文编号（W 开头）；has_pdf：有开放的 PDF（首页推荐拿它做封面图）。"""
    kind: str
    title: str
    meta: str
    abstract: str
    url: str
    full_text: str | None = None
    work_id: str | None = None
    has_pdf: bool = False


def s(obj: Any, name: str) -> str | None:
    v = obj.get(name) if isinstance(obj, dict) else None
    return v if isinstance(v, str) else None


def short_id(full: str | None) -> str | None:
    """「https://openalex.org/W123」→「W123」。"""
    return None if full is None else full[full.rfind("/") + 1:]


def abstract_of(work: dict[str, Any], limit: int = 600) -> str:
    """OpenAlex 的摘要是「词 → 位置」倒排表，拼回原文。"""
    inv = work.get("abstract_inverted_index")
    if not isinstance(inv, dict):
        return ""
    words: dict[int, str] = {}
    for word, positions in inv.items():
        for pos in positions if isinstance(positions, list) else []:
            if isinstance(pos, int) and not isinstance(pos, bool):
                words[pos] = word
    text = " ".join(words[i] for i in sorted(words))
    return text[:limit] + "…" if len(text) > limit else text


def full_text_url(work: dict[str, Any]) -> str | None:
    """开放获取的全文：优先 PDF，其次出版社的全文页；不是开放获取就没有。"""
    best = work.get("best_oa_location")
    if isinstance(best, dict):
        u = s(best, "pdf_url") or s(best, "landing_page_url")
        if u and u.strip():
            return u
    oa = work.get("open_access")
    if isinstance(oa, dict) and oa.get("is_oa") is True:
        return s(oa, "oa_url")
    return None


def has_pdf(work: dict[str, Any]) -> bool:
    """有没有哪一处给了开放的 PDF 地址。"""
    best = work.get("best_oa_location")
    if isinstance(best, dict) and s(best, "pdf_url"):
        return True
    locs = work.get("locations")
    return isinstance(locs, list) and any(isinstance(x, dict) and s(x, "pdf_url") for x in locs)


def _works(root: Any) -> list[Item]:
    out: list[Item] = []
    for w in root.get("results") or [] if isinstance(root, dict) else []:
        if not isinstance(w, dict):
            continue
        title = s(w, "display_name") or ""
        if not title:
            continue
        year = w.get("publication_year")
        year = str(year) if isinstance(year, int) and not isinstance(year, bool) else ""
        cited = w.get("cited_by_count") if isinstance(w.get("cited_by_count"), int) else 0
        venue = None
        pl = w.get("primary_location")
        if isinstance(pl, dict) and isinstance(pl.get("source"), dict):
            venue = s(pl["source"], "display_name")
        link = s(w, "doi") or s(w, "id") or ""
        meta = " · ".join(x for x in (venue, year, f"被引 {cited}" if cited > 0 else None) if x)
        out.append(Item("论文", title, meta, abstract_of(w), link, full_text_url(w), short_id(s(w, "id")), has_pdf(w)))
    return out


def _get_json(url: str, params: dict[str, Any], timeout: float = 20.0) -> Any:
    with client(timeout) as c:
        resp = c.get(url, params={k: v for k, v in params.items() if v not in (None, "")})
        resp.raise_for_status()
        return resp.json()


def papers(query: str, take: int, mailto: str | None = None, *, full_text_only: bool = False) -> list[Item]:
    """full_text_only：只要有开放全文的（要读具体实验条件时用）。连不上抛 httpx.HTTPError。"""
    return _works(_get_json(f"{OPENALEX}/works", {
        "search": query, "per-page": take, "filter": "is_oa:true" if full_text_only else None,
        "select": _WORK_FIELDS, "mailto": (mailto or "").strip()}))


def recent_papers(query: str, page: int, take: int, mailto: str | None = None) -> list[Item]:
    """首页「为你推荐」：近三年的期刊论文，按和这个方向的相关度排，能翻页。"""
    since = (datetime.now(timezone.utc) - timedelta(days=3 * 365)).strftime("%Y-%m-%d")
    return _works(_get_json(f"{OPENALEX}/works", {
        "search": query, "filter": f"from_publication_date:{since},type:article", "per-page": take, "page": page,
        "select": _WORK_FIELDS + ",locations", "mailto": (mailto or "").strip()}))


# ── 专利 ────────────────────────────────────────────────

_token: str | None = None
_token_expires = 0.0
_token_lock = threading.Lock()


class PatentError(Exception):
    """专利库没查成（密钥不对、对方报错）。"""


def _epo_token(key: str, secret: str) -> str:
    global _token, _token_expires
    with _token_lock:
        if _token is not None and time.time() < _token_expires:
            return _token
        basic = base64.b64encode(f"{key}:{secret}".encode()).decode()
        with client() as c:
            resp = c.post(f"{EPO}/auth/accesstoken", data={"grant_type": "client_credentials"},
                          headers={"Authorization": f"Basic {basic}"})
        if resp.status_code >= 400:
            raise PatentError(f"欧洲专利局接口认证失败（{resp.status_code}），请检查密钥")
        body = resp.json()
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise PatentError("欧洲专利局接口没有给出令牌")
        try:
            secs = int(str(body.get("expires_in")))
        except (TypeError, ValueError):
            secs = 1200
        _token, _token_expires = token, time.time() + max(60, secs - 60)
        return token


def _collect(el: Any, key: str, into: list[Any]) -> None:
    if isinstance(el, dict):
        for k, v in el.items():
            if k == key:
                into.extend(v) if isinstance(v, list) else into.append(v)
            else:
                _collect(v, key, into)
    elif isinstance(el, list):
        for x in el:
            _collect(x, key, into)


def _texts(el: Any, key: str) -> list[tuple[str | None, str]]:
    """某个键下面所有 "$" 文字（带 @lang）。OPS 的 JSON 是 XML 直译，单个和多个的形状不一样，这里统一抹平。"""
    nodes: list[Any] = []
    _collect(el, key, nodes)
    out: list[tuple[str | None, str]] = []

    def walk(n: Any, lang: str | None) -> None:
        if isinstance(n, dict):
            here = n.get("@lang") if isinstance(n.get("@lang"), str) else lang
            if isinstance(n.get("$"), str):
                out.append((here, n["$"]))
            for k, v in n.items():
                if k != "$":
                    walk(v, here)
        elif isinstance(n, list):
            for x in n:
                walk(x, lang)

    for n in nodes:
        walk(n, None)
    return out


def _attr(d: Any, name: str) -> str:
    v = d.get(name) if isinstance(d, dict) else None
    return "" if v is None else str(v)


def patents(query: str, take: int, key: str, secret: str) -> list[Item]:
    token = _epo_token(key, secret)
    # CQL：标题或摘要里同时出现这些词
    cql = 'ta all "' + query.replace('"', " ") + '"'
    with client() as c:
        resp = c.get(f"{EPO}/rest-services/published-data/search/biblio", params={"q": cql, "Range": f"1-{take}"},
                     headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    if resp.status_code == 404:
        return []                              # 没有结果时 OPS 回 404
    resp.raise_for_status()
    docs: list[Any] = []
    _collect(resp.json(), "exchange-document", docs)
    out: list[Item] = []
    for d in docs[:take]:
        cc, no, kind = _attr(d, "@country"), _attr(d, "@doc-number"), _attr(d, "@kind")
        bib = d.get("bibliographic-data", d) if isinstance(d, dict) else d
        titles = _texts(bib, "invention-title")
        title = (next((t for lang, t in titles if lang == "zh"), None) or next((t for lang, t in titles if lang == "en"), None)
                 or (titles[0][1] if titles else None) or f"{cc}{no}")
        applicants: list[str] = []
        for _, t in _texts(bib, "applicant-name"):
            if t and t.strip() and t not in applicants:
                applicants.append(t)
        date = next((t for _, t in _texts(bib, "date") if t and len(t) == 8), None)
        abstract = " ".join(t for lang, t in _texts(d, "abstract") if lang in ("en", "zh", None)).strip()
        meta = " · ".join(x for x in (f"{cc}{no}{kind}", date[:4] if date else None,
                                      "申请人：" + "、".join(applicants[:2]) if applicants else None) if x)
        out.append(Item("专利", title, meta, abstract[:600] + "…" if len(abstract) > 600 else abstract,
                        f"https://worldwide.espacenet.com/patent/search?q=pn%3D{quote(cc + no + kind)}"))
    return out
