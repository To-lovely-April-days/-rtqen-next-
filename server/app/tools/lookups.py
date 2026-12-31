"""查公开数据库的三个客户端（照搬老系统 ToolClients.cs 里的 PubChemClient 和 LiteratureClient.cs）：

- PubChem：化学品的公开数据（美国国家医学图书馆，免费、不用注册）。名称要用英文名或 CAS 号。
- OpenAlex：论文（免费、不用注册，覆盖全球大部分期刊）。
- 欧洲专利局 OPS：专利（免费，要在 developers.epo.org 注册拿一对密钥；含中国专利）。没配密钥就只查论文。

都是出外网的：一律走 ``outbound.public_request``（只连公网、不跟着跳进内网）；发出去的搜索词由调用的工具先隐去内部信息。
连不上、回的东西读不懂，抛 ``LookupFailed``。
"""
from __future__ import annotations

import base64
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from app.tools import outbound


class LookupFailed(Exception):
    """外面的数据库这次没查成。"""


def _get_json(url: str, *, headers: dict[str, str] | None = None, seconds: float = 25.0, missing_ok: bool = False) -> Any:
    try:
        resp = outbound.public_request("GET", url, headers=headers, seconds=seconds)
    except outbound.FetchError as e:
        raise LookupFailed(str(e)) from e
    if resp.status_code == 404 and missing_ok:
        return None
    if resp.status_code >= 300:
        raise LookupFailed(f"HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as e:
        raise LookupFailed("回的不是 JSON") from e


# ── PubChem ──────────────────────────────────────────

PUBCHEM = "https://pubchem.ncbi.nlm.nih.gov/rest"
_CAS = re.compile(r"^\d{2,7}-\d{2}-\d$")
_H_CODE = re.compile(r"^H\d{3}")
_HEADINGS = (("Boiling Point", "沸点"), ("Melting Point", "熔点"), ("Flash Point", "闪点"), ("Vapor Pressure", "蒸气压"),
             ("Density", "密度"), ("Solubility", "溶解性"), ("Autoignition Temperature", "自燃温度"), ("Decomposition", "分解"),
             ("Corrosivity", "腐蚀性"), ("Stability/Shelf Life", "稳定性"))


@dataclass
class ChemInfo:
    cid: int
    title: str
    formula: str | None
    weight: str | None
    cas: str | None
    iupac: str | None
    props: dict[str, list[str]] = field(default_factory=dict)
    hazards: list[str] = field(default_factory=list)
    pictograms: list[str] = field(default_factory=list)


def _text(v: Any) -> str | None:
    if v is None or isinstance(v, (dict, list)):
        return None
    return v if isinstance(v, str) else str(v)


def _section_strings(cid: int, heading: str, with_markup: bool = False) -> list[str]:
    """PUG View 的某个小节下所有文字值（含数值 + 单位）。小节不存在返回空。"""
    try:
        doc = _get_json(f"{PUBCHEM}/pug_view/data/compound/{cid}/JSON?heading={quote(heading, safe='')}")
    except LookupFailed:
        return []
    out: list[str] = []

    def walk(el: Any) -> None:
        if isinstance(el, dict):
            v = el.get("Value")
            if isinstance(v, dict):
                for x in v.get("StringWithMarkup") or []:
                    if not isinstance(x, dict):
                        continue
                    if isinstance(x.get("String"), str) and x["String"]:
                        out.append(x["String"])
                    if with_markup:
                        for m in x.get("Markup") or []:
                            if isinstance(m, dict) and m.get("Type") == "Icon" and m.get("Extra") is not None:
                                out.append("pictogram:" + str(m["Extra"]))
                if isinstance(v.get("Number"), list):
                    out.append(" ".join(str(n) for n in v["Number"]) + (" " + str(v["Unit"]) if v.get("Unit") is not None else ""))
            for k, child in el.items():
                if k != "Value":
                    walk(child)
        elif isinstance(el, list):
            for x in el:
                walk(x)

    walk(doc)
    return list(dict.fromkeys(out))


def pubchem_lookup(name_or_cas: str) -> ChemInfo | None:
    """查一种化学品。PubChem 里没有返回 None；连不上抛 LookupFailed。"""
    name = (name_or_cas or "").strip()
    found = _get_json(f"{PUBCHEM}/pug/compound/name/{quote(name, safe='')}/cids/JSON", missing_ok=True)
    if found is None:
        return None
    try:
        cid = int(found["IdentifierList"]["CID"][0])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    title, formula, weight, iupac = name, None, None, None
    try:
        row = _get_json(f"{PUBCHEM}/pug/compound/cid/{cid}/property/Title,MolecularFormula,MolecularWeight,IUPACName/JSON")["PropertyTable"]["Properties"][0]
        title = _text(row.get("Title")) or title
        formula, weight, iupac = _text(row.get("MolecularFormula")), _text(row.get("MolecularWeight")), _text(row.get("IUPACName"))
    except (KeyError, IndexError, TypeError) as e:
        raise LookupFailed("PubChem 回的东西读不懂") from e
    cas: str | None = None
    try:
        syn = _get_json(f"{PUBCHEM}/pug/compound/cid/{cid}/synonyms/JSON")
        cas = next((x for x in syn["InformationList"]["Information"][0]["Synonym"] if isinstance(x, str) and _CAS.match(x)), None)
    except (LookupFailed, KeyError, IndexError, TypeError):
        pass
    props: dict[str, list[str]] = {}
    for heading, label in _HEADINGS:
        vals = _section_strings(cid, heading)
        if vals:
            props[label] = [v[:160] + "…" if len(v) > 160 else v for v in vals[:3]]
    ghs = _section_strings(cid, "GHS Classification", with_markup=True)
    hazards = list(dict.fromkeys(s.split("[")[0].strip() for s in ghs if _H_CODE.match(s)))[:12]
    pictos = list(dict.fromkeys(s[len("pictogram:"):] for s in ghs if s.startswith("pictogram:")))[:9]
    return ChemInfo(cid, title, formula, weight, cas, iupac, props, hazards, pictos)


# ── 论文（OpenAlex）─────────────────────────────────

@dataclass
class LitItem:
    kind: str                       # 论文 / 专利
    title: str
    meta: str
    abstract: str
    url: str
    full_text: str | None = None    # 开放获取的全文地址（PDF 或出版社全文页），没有就是 None
    work_id: str | None = None


def _s(d: Any, key: str) -> str | None:
    if not isinstance(d, dict):
        return None
    return _text(d.get(key))


def full_text_url(w: dict[str, Any]) -> str | None:
    """开放获取的全文：优先 PDF，其次出版社的全文页；不是开放获取就没有。"""
    b = w.get("best_oa_location")
    if isinstance(b, dict):
        u = _s(b, "pdf_url") or _s(b, "landing_page_url")
        if u and u.strip():
            return u
    oa = w.get("open_access")
    if isinstance(oa, dict) and oa.get("is_oa") is True:
        return _s(oa, "oa_url")
    return None


def _abstract(w: dict[str, Any]) -> str:
    """OpenAlex 的摘要是「词 → 位置」倒排表，拼回原文。"""
    inv = w.get("abstract_inverted_index")
    if not isinstance(inv, dict):
        return ""
    words: dict[int, str] = {}
    for word, positions in inv.items():
        for pos in positions if isinstance(positions, list) else []:
            if isinstance(pos, int) and not isinstance(pos, bool):
                words[pos] = word
    text = " ".join(words[i] for i in sorted(words))
    return text[:600] + "…" if len(text) > 600 else text


def parse_works(doc: Any) -> list[LitItem]:
    out: list[LitItem] = []
    for w in (doc.get("results") if isinstance(doc, dict) else None) or []:
        if not isinstance(w, dict):
            continue
        title = _s(w, "display_name") or ""
        if not title:
            continue
        year = str(w["publication_year"]) if isinstance(w.get("publication_year"), int) else ""
        cited = w["cited_by_count"] if isinstance(w.get("cited_by_count"), int) else 0
        venue = None
        pl = w.get("primary_location")
        if isinstance(pl, dict) and isinstance(pl.get("source"), dict):
            venue = _s(pl["source"], "display_name")
        wid = _s(w, "id")
        link = _s(w, "doi") or wid or ""
        meta = " · ".join(x for x in (venue, year, f"被引 {cited}" if cited > 0 else None) if x)
        out.append(LitItem("论文", title, meta, _abstract(w), link, full_text_url(w), wid.rsplit("/", 1)[-1] if wid else None))
    return out


def papers(query: str, take: int, mailto: str | None, full_text_only: bool = False) -> list[LitItem]:
    """查论文。full_text_only：只要有开放全文的（要读具体实验条件时用）。"""
    url = (f"https://api.openalex.org/works?search={quote(query, safe='')}&per-page={take}"
           + ("&filter=is_oa:true" if full_text_only else "")
           + "&select=id,doi,display_name,publication_year,cited_by_count,primary_location,abstract_inverted_index,open_access,best_oa_location"
           + (f"&mailto={quote(mailto.strip(), safe='')}" if mailto and mailto.strip() else ""))
    return parse_works(_get_json(url))


# ── 专利（欧洲专利局 OPS）───────────────────────────

_token: str | None = None
_token_expires = 0.0
_token_owner = ""
_token_lock = threading.Lock()


def _epo_token(key: str, secret: str) -> str:
    global _token, _token_expires, _token_owner
    with _token_lock:
        if _token is not None and time.time() < _token_expires and _token_owner == key:
            return _token
        basic = base64.b64encode(f"{key}:{secret}".encode("utf-8")).decode("ascii")
        try:
            resp = outbound.public_request("POST", "https://ops.epo.org/3.2/auth/accesstoken",
                                           headers={"Authorization": f"Basic {basic}"}, data={"grant_type": "client_credentials"})
        except outbound.FetchError as e:
            raise LookupFailed(str(e)) from e
        if resp.status_code >= 300:
            raise LookupFailed(f"欧洲专利局接口认证失败（{resp.status_code}），请检查密钥")
        try:
            doc = resp.json()
            _token = str(doc["access_token"])
        except (ValueError, KeyError, TypeError) as e:
            raise LookupFailed("欧洲专利局接口认证回的东西读不懂") from e
        try:
            secs = int(str(doc.get("expires_in")))
        except (TypeError, ValueError):
            secs = 1200
        _token_expires = time.time() + max(60, secs - 60)
        _token_owner = key
        return _token


def forget_epo_token() -> None:
    global _token
    with _token_lock:
        _token = None


def _collect(el: Any, key: str, into: list[Any]) -> None:
    if isinstance(el, dict):
        for k, v in el.items():
            if k == key:
                if isinstance(v, list):
                    into.extend(v)
                else:
                    into.append(v)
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
            here = _s(n, "@lang") or lang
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


def parse_patents(doc: Any, take: int) -> list[LitItem]:
    docs: list[Any] = []
    _collect(doc, "exchange-document", docs)
    out: list[LitItem] = []
    for d in docs[:take]:
        if not isinstance(d, dict):
            continue
        cc, no, kind = _s(d, "@country") or "", _s(d, "@doc-number") or "", _s(d, "@kind") or ""
        bib = d.get("bibliographic-data") if isinstance(d.get("bibliographic-data"), (dict, list)) else d
        titles = _texts(bib, "invention-title")
        title = (next((t for lang, t in titles if lang == "zh"), None) or next((t for lang, t in titles if lang == "en"), None)
                 or (titles[0][1] if titles else None) or f"{cc}{no}")
        applicants = list(dict.fromkeys(t for _, t in _texts(bib, "applicant-name") if t and t.strip()))[:2]
        date = next((t for _, t in _texts(bib, "date") if t is not None and len(t) == 8), None)
        abstract = " ".join(t for lang, t in _texts(d, "abstract") if lang in ("en", "zh", None)).strip()
        meta = " · ".join(x for x in (f"{cc}{no}{kind}", date[:4] if date else None,
                                       "申请人：" + "、".join(applicants) if applicants else None) if x)
        out.append(LitItem("专利", title, meta, abstract[:600] + "…" if len(abstract) > 600 else abstract,
                           f"https://worldwide.espacenet.com/patent/search?q=pn%3D{cc}{no}{kind}"))
    return out


def patents(query: str, take: int, key: str, secret: str) -> list[LitItem]:
    """查专利。没有结果时 OPS 回 404，算查到 0 条。"""
    token = _epo_token(key, secret)
    cql = 'ta all "' + query.replace('"', " ") + '"'      # 标题或摘要里同时出现这些词
    url = f"https://ops.epo.org/3.2/rest-services/published-data/search/biblio?q={quote(cql, safe='')}&Range=1-{take}"
    try:
        resp = outbound.public_request("GET", url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}, seconds=25.0)
    except outbound.FetchError as e:
        raise LookupFailed(str(e)) from e
    if resp.status_code == 404:
        return []
    if resp.status_code >= 300:
        raise LookupFailed(f"HTTP {resp.status_code}")
    try:
        return parse_patents(resp.json(), take)
    except ValueError as e:
        raise LookupFailed("回的不是 JSON") from e
