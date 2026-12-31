"""查论文、专利：OpenAlex 和欧洲专利局的回话怎么读，搜索词出外网前隐去内部信息，只连公网。"""
from __future__ import annotations

import base64
from urllib.parse import parse_qs

import httpx

from app.tools import literature, lookups, outbound
from tests.tools.conftest import rtqen, text_of

WORKS = {"results": [
    {"id": "https://openalex.org/W123", "doi": "https://doi.org/10.1000/abc", "display_name": "Continuous polycondensation of nylon 66",
     "publication_year": 2021, "cited_by_count": 37,
     "primary_location": {"source": {"display_name": "Chemical Engineering Journal"}},
     "abstract_inverted_index": {"Nylon": [0], "66": [1], "is": [2], "made": [3], "at": [4], "275": [5], "°C": [6]},
     "open_access": {"is_oa": True, "oa_url": "https://example.org/oa"},
     "best_oa_location": {"pdf_url": "https://example.org/paper.pdf", "landing_page_url": "https://example.org/landing"}},
    {"id": "https://openalex.org/W456", "doi": None, "display_name": "Closed paper", "publication_year": 2019, "cited_by_count": 0,
     "primary_location": None, "abstract_inverted_index": None, "open_access": {"is_oa": False}, "best_oa_location": None},
    {"id": "https://openalex.org/W789", "display_name": ""},
]}

PATENTS = {"ops:world-patent-data": {"ops:biblio-search": {"ops:search-result": {"exchange-documents": [
    {"exchange-document": {"@country": "CN", "@doc-number": "112345678", "@kind": "A",
                           "bibliographic-data": {
                               "publication-reference": {"document-id": [{"date": {"$": "20210312"}}]},
                               "invention-title": [{"@lang": "en", "$": "Hydrogenation reactor"}, {"@lang": "zh", "$": "一种加氢反应釜"}],
                               "parties": {"applicants": {"applicant": [{"applicant-name": {"name": {"$": "某某化工设备有限公司"}}}]}}},
                           "abstract": [{"@lang": "zh", "p": {"$": "本发明公开了一种带磁力密封的加氢反应釜。"}}]}},
]}}}}


def test_openalex_works_are_read_into_items():
    items = lookups.parse_works(WORKS)
    assert len(items) == 2                                                    # 没标题的不要
    first = items[0]
    assert first.kind == "论文" and first.title == "Continuous polycondensation of nylon 66"
    assert first.meta == "Chemical Engineering Journal · 2021 · 被引 37"
    assert first.abstract == "Nylon 66 is made at 275 °C"                     # 倒排的摘要拼回原文
    assert first.url == "https://doi.org/10.1000/abc" and first.full_text == "https://example.org/paper.pdf" and first.work_id == "W123"
    assert items[1].meta == "2019" and items[1].full_text is None and items[1].url == "https://openalex.org/W456"
    assert lookups.full_text_url({"open_access": {"is_oa": True, "oa_url": "https://x/oa"}}) == "https://x/oa"


def test_epo_results_are_flattened():
    items = lookups.parse_patents(PATENTS, 6)
    assert len(items) == 1
    p = items[0]
    assert p.kind == "专利" and p.title == "一种加氢反应釜"                      # 有中文标题用中文的
    assert p.meta == "CN112345678A · 2021 · 申请人：某某化工设备有限公司"
    assert p.abstract == "本发明公开了一种带磁力密封的加氢反应釜。"
    assert p.url == "https://worldwide.espacenet.com/patent/search?q=pn%3DCN112345678A"


class Outside:
    """假的 OpenAlex + 欧洲专利局。"""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.headers["host"]
        if host == "api.openalex.org":
            return httpx.Response(200, json=WORKS)
        if host == "ops.epo.org" and request.url.path.endswith("/auth/accesstoken"):
            want = "Basic " + base64.b64encode(b"key1:secret1").decode()
            if request.headers.get("authorization") != want:
                return httpx.Response(401, json={})
            assert parse_qs(request.content.decode()) == {"grant_type": ["client_credentials"]}
            return httpx.Response(200, json={"access_token": "tok", "expires_in": "1200"})
        if host == "ops.epo.org":
            assert request.headers["authorization"] == "Bearer tok"
            return httpx.Response(200, json=PATENTS)
        return httpx.Response(500)

    def queries(self, host: str) -> list[str]:
        return [parse_qs(r.url.query.decode()).get("search", parse_qs(r.url.query.decode()).get("q", [""]))[0]
                for r in self.requests if r.headers["host"] == host and "accesstoken" not in r.url.path]


def test_search_literature_papers_only_when_no_patent_key(run_tool, make_user, public_http, audit_rows):
    outside = Outside()
    public_http(outside)
    r = run_tool(make_user(), "search_literature", {"query": "nylon 66 continuous polycondensation", "full_text_only": True})
    assert not r.is_error, text_of(r)
    assert "（专利检索还没配置欧洲专利局密钥，这次只查了论文）" in text_of(r)
    assert "[1] 论文｜Continuous polycondensation of nylon 66（Chemical Engineering Journal · 2021 · 被引 37）" in text_of(r)
    assert "开放全文：https://example.org/paper.pdf（要具体条件时用 open_webpage 打开读全文）" in text_of(r)
    assert "is_oa:true" in outside.requests[0].url.query.decode()
    card = rtqen(r)["cards"][0]
    assert card["kind"] == "lit" and card["papers"] == 2 and card["patents"] == 0 and len(card["notes"]) == 1
    assert card["items"][0] == {"n": 1, "kind": "论文", "title": "Continuous polycondensation of nylon 66",
                                "meta": "Chemical Engineering Journal · 2021 · 被引 37", "abstract": "Nylon 66 is made at 275 °C",
                                "url": "https://doi.org/10.1000/abc", "fullText": "https://example.org/paper.pdf"}
    assert rtqen(r)["step"]["result"] == "专利 0 · 论文 2"
    assert audit_rows("tool.search_literature")[-1].detail["query"] == "nylon 66 continuous polycondensation"


def test_search_literature_with_patents(run_tool, make_user, public_http, set_config):
    set_config("assistant.epo_api_key", "key1")
    set_config("assistant.epo_secret_api_key", "secret1")
    outside = Outside()
    public_http(outside)
    r = run_tool(make_user(), "search_literature", {"query": "hydrogenation reactor", "kind": "patent"})
    assert "[1] 专利｜一种加氢反应釜（CN112345678A · 2021 · 申请人：某某化工设备有限公司）" in text_of(r)
    assert rtqen(r)["cards"][0]["patents"] == 1 and rtqen(r)["cards"][0]["papers"] == 0
    assert outside.queries("ops.epo.org") == ['ta all "hydrogenation reactor"']
    assert literature.check_patent_key("key1", "secret1") is True
    assert literature.check_patent_key("key1", "wrong") is False


def test_customer_names_and_money_never_leave_in_the_query(run_tool, make_user, public_http, audit_rows):
    outbound.register_sensitive_terms(lambda db, user: (["华东石化"], ["P-2024-018"]))
    outside = Outside()
    public_http(outside)
    r = run_tool(make_user(), "search_literature", {"query": "华东石化 P-2024-018 加氢釜 报价 380万元 hydrogenation", "kind": "paper"})
    sent = outside.queries("api.openalex.org")[0]
    assert "华东石化" not in sent and "P-2024-018" not in sent and "380" not in sent
    assert sent == "某客户 某项目 加氢釜 报价 某金额 hydrogenation"
    assert rtqen(r)["cards"][0]["query"] == sent
    row = audit_rows("tool.search_literature")[-1]
    assert row.detail["redacted"] is True and "华东石化" not in row.detail["query"]


def test_nothing_found_and_library_down(run_tool, make_user, public_http):
    public_http(lambda request: httpx.Response(200, json={"results": []}))
    r = run_tool(make_user(), "search_literature", {"query": "zzzz", "kind": "paper"})
    assert "没检索到相关的论文" in text_of(r) and rtqen(r)["step"]["empty"]

    def down(request):
        raise httpx.ReadTimeout("slow")

    public_http(down)
    r = run_tool(make_user(), "search_literature", {"query": "nylon", "kind": "paper"})
    assert "论文库这次没连上" in text_of(r)
