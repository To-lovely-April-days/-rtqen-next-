"""首页「为你推荐」：方向目录、选方向、推论文（穿插公司资料）、从记忆里读方向、论文封面。"""
from __future__ import annotations

import io
import json

import httpx
import pytest

from app.modules.discover import catalog, covers, service
from app.modules.lit_tasks import fetch, sources


def _work(n, title, doi=None, pdf=None):
    return {"id": f"https://openalex.org/W{10000 + n}", "doi": doi or f"https://doi.org/10.9999/x{n}",
            "display_name": title, "publication_year": 2025, "cited_by_count": n,
            "primary_location": {"source": {"display_name": "Chem Eng J"}}, "abstract_inverted_index": {"a": [0]},
            "best_oa_location": {"pdf_url": pdf} if pdf else None, "open_access": {"is_oa": bool(pdf)}, "locations": []}


@pytest.fixture()
def openalex():
    seen: list[dict] = []
    state = {"down": False}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        if state["down"]:
            return httpx.Response(503)
        q = request.url.params.get("search", "")
        return httpx.Response(200, json={"results": [
            _work(1, f"<i>Plain</i> paper about {q}"),
            _work(2, f"Elsevier paper about {q}", doi="https://doi.org/10.1016/j.cej.2025.1"),
            _work(3, f"Open paper about {q}", pdf="https://repo.example.org/p.pdf"),
            _work(4, "Same title everywhere"),
        ]})

    sources.set_transport(httpx.MockTransport(handler))
    return seen, state


def test_topics_and_interests(auth_client):
    c = auth_client(role="presales")
    tabs = c.get("/api/discover/topics").json()
    assert [t["name"] for t in tabs] == ["查机理", "算参数", "诊异常", "优运行", "出文件"]
    assert tabs[0]["groups"][0] == {"name": "反应与催化机理", "tags": ["动力学", "失活", "副反应路径", "催化剂匹配"]}
    assert sum(len(g["tags"]) for t in tabs for g in t["groups"]) == len(catalog.CATALOG) == 40

    assert c.get("/api/discover/interests").json() == {"picked": False, "interests": []}
    r = c.put("/api/discover/interests", json={"interests": ["腐蚀", "不存在的", "腐蚀", "换热计算"]})
    assert r.json() == {"interests": ["腐蚀", "换热计算"]}
    assert c.get("/api/discover/interests").json() == {"picked": True, "interests": ["腐蚀", "换热计算"]}
    # 点了「跳过」：空的也存，以后不再弹
    c.put("/api/discover/interests", json={"interests": []})
    assert c.get("/api/discover/interests").json() == {"picked": True, "interests": []}


def test_recommend_by_picked_interests_dedupes_and_caches(auth_client, openalex):
    seen, _ = openalex
    c = auth_client(role="presales")
    c.put("/api/discover/interests", json={"interests": ["腐蚀", "换热计算"]})
    r = c.get("/api/discover/recommend?page=1").json()
    assert sorted(p["search"] for p in seen) == ["corrosion chemical process equipment", "heat exchanger design"]
    assert all(p["page"] == "1" and "from_publication_date" in p["filter"] for p in seen)
    items = r["items"]
    assert {i["tag"] for i in items} == {"腐蚀", "换热计算"} and all(i["kind"] == "paper" for i in items)
    titles = [i["title"] for i in items]
    assert len(titles) == len(set(titles)) and titles.count("Same title everywhere") == 1     # 标题一样的只留一篇
    assert not any("<i>" in t for t in titles)
    # 拿得到图的（Elsevier、有开放 PDF 的）排前面，给封面地址；别的没有
    first = items[0]
    assert first["cover"] in ("/api/discover/cover/W10002", "/api/discover/cover/W10003")
    assert any(i["cover"] is None for i in items)
    assert items[0]["meta"].startswith("Chem Eng J · 2025") and items[0]["url"].startswith("https://doi.org/")
    assert r["more"] is False                         # 一页不满 12 篇
    c.get("/api/discover/recommend?page=1")
    assert len(seen) == 2                             # 同样几个方向共用缓存


def test_recommend_defaults_and_reports_source_down(auth_client, openalex):
    seen, state = openalex
    c = auth_client(role="presales")
    r = c.get("/api/discover/recommend").json()
    assert len(seen) == 6 and len(r["items"]) == 12 and r["more"] is True       # 没选过：用「查机理」那一栏，每页轮 6 个
    state["down"] = True
    r = c.get("/api/discover/recommend?page=2").json()
    assert r == {"items": [], "more": False, "error": "论文库暂时连不上，过一会儿再看"}


def test_memory_topics_come_first(auth_client, openalex, model):
    seen, _ = openalex
    provider = lambda db, me: ["在做 50L 加氢釜的放大，客户是华东理工", "喜欢表格"]  # noqa: E731
    from app.modules.home import service as home_service

    home_service.register_memories(provider)
    try:
        model.reply = lambda text: '好的 [{"tag":"加氢釜放大","query":"hydrogenation reactor scale-up"},{"tag":"","query":"x"}]'
        c = auth_client(role="presales")
        r = c.get("/api/discover/recommend").json()
        assert "50L 加氢釜的放大" in model.prompts[0] and "最多 3 个" in model.prompts[0]
        assert [p["search"] for p in seen] == ["hydrogenation reactor scale-up"]
        assert {i["tag"] for i in r["items"]} == {"加氢釜放大"}
        c.get("/api/discover/recommend?page=2")
        assert len(model.prompts) == 1                # 记忆没变就用上次读的
    finally:
        home_service._memory_providers.remove(provider)


def test_parse_memory_topics_is_strict():
    ok = service.parse_memory_topics('[{"tag":"加氢釜放大","query":"hydrogenation scale-up"},{"tag":"太长太长太长太长太长太长太长","query":"abc"},'
                                     '{"tag":"a","query":"ab"},"x",{"tag":"b","query":"bcd"},{"tag":"c","query":"cde"},{"tag":"d","query":"def"}]')
    assert [(t.name, t.query, t.tab) for t in ok] == [("加氢釜放大", "hydrogenation scale-up", "记忆"), ("b", "bcd", "记忆"),
                                                     ("c", "cde", "记忆")]
    assert service.parse_memory_topics("读不出") == [] and service.parse_memory_topics("[坏的") == []


def test_mix_puts_company_docs_at_2_5_8_11():
    papers = [{"title": f"p{i}"} for i in range(12)]
    docs = [{"title": f"d{i}"} for i in range(4)]
    out = service.mix(papers, docs)
    assert [i for i, x in enumerate(out) if x["title"].startswith("d")] == [1, 4, 7, 10]
    assert [x["title"] for x in service.mix([], docs[:2])] == ["d0", "d1"]


def test_company_docs_follow_search_permissions(auth_client, admin_client, kb, db, openalex):
    from app.core.deps import build_current_user
    from tests.documents.conftest import approve, found_ids, upload_mine

    uploader = auth_client(role="presales")
    doc_id = upload_mine(uploader, name="腐蚀机理手册.txt", text="设备失效机理 腐蚀：氯离子引起的点蚀和应力腐蚀开裂。")["docId"]
    assert approve(admin_client, doc_id) == 1
    reader = auth_client(role="presales")
    assert found_ids(reader, "设备失效机理 腐蚀") == {doc_id}
    topics = [t for t in catalog.CATALOG if t.name == "腐蚀"]

    def me_of(client):
        return build_current_user(db, client.user.id, check_session=False)

    (doc,) = service.company_docs(db, me_of(reader), kb, topics)
    assert (doc["kind"], doc["docId"], doc["fileName"], doc["tag"], doc["cover"], doc["url"]) == (
        "doc", doc_id, "腐蚀机理手册.txt", "腐蚀", None, "")
    assert doc["meta"].startswith("公司资料")
    # 自己传的不推给自己；没有问答权限的查不到
    assert service.company_docs(db, me_of(uploader), kb, topics) == []
    assert service.company_docs(db, me_of(auth_client(permissions=[])), kb, topics) == []
    # 穿插在论文里：第 2 张
    reader.put("/api/discover/interests", json={"interests": ["腐蚀"]})
    items = reader.get("/api/discover/recommend").json()["items"]
    assert items[1]["kind"] == "doc" and items[0]["kind"] == "paper"
    # 封面现在做不了：核过权限后回 404
    assert reader.get(f"/api/discover/doc-cover/{doc_id}").json()["code"] == "NO_COVER"
    assert auth_client(permissions=[]).get(f"/api/discover/doc-cover/{doc_id}").json()["code"] == "NOT_FOUND"


class Net(fetch.BinaryFetcher):
    """假的下载：按网址给东西。"""

    def __init__(self, table):
        super().__init__()
        self.table, self.urls = table, []

    def get_bytes(self, url, *, cap, accept="*/*", seconds=90.0, hops=5):
        self.urls.append(url)
        data = self.table.get(url)
        return (404, b"", "text/html") if data is None else (200, data, "application/octet-stream")


JPEG = b"\xff\xd8\xff\xe0" + b"0" * 3000


def test_cover_from_publisher_image_server_is_stored(auth_client, set_config):
    set_config("assistant.openalex_mailto", "lib@example.org")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.url.params.get("mailto") == "lib@example.org"
        return httpx.Response(200, json={"doi": "https://doi.org/10.1016/j.cej.2025.1", "locations": [
            {"landing_page_url": "https://www.sciencedirect.com/science/article/pii/S1385894725000012", "pdf_url": None}]})

    sources.set_transport(httpx.MockTransport(handler))
    ga = "https://ars.els-cdn.com/content/image/1-s2.0-S1385894725000012-ga1.jpg"
    net = Net({ga: JPEG})
    fetch.set_fetcher(net)
    c = auth_client(role="presales")
    r = c.get("/api/discover/cover/W10002")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content == JPEG
    assert "max-age=604800" in r.headers["cache-control"] and net.urls == [ga]
    assert c.get("/api/discover/cover/W10002").content == JPEG and len(calls) == 1 and net.urls == [ga]    # 存着的直接取
    assert c.get("/api/discover/cover/不是编号").status_code == 404
    assert covers.image_urls("10.1007/s11705-025-2501-3", [])[0].endswith("11705_2025_2501_Fig1_HTML.png")


def test_cover_falls_back_to_largest_figure_in_open_pdf_and_remembers_failure(auth_client, monkeypatch):
    from PIL import Image

    pic = io.BytesIO()
    Image.new("RGB", (900, 600), (200, 30, 30)).save(pic, "PNG")
    made: list[bytes] = []

    def fake_figure(pdf, *a, **k):
        made.append(pdf)
        return None if b"empty" in pdf else b"\xff\xd8\xff\xe0figure" + b"0" * 2500

    monkeypatch.setattr(covers, "figure_from_pdf", fake_figure)
    works = {"/works/W20001": {"doi": "https://doi.org/10.3390/x1", "best_oa_location": {"pdf_url": "https://mdpi.example/a.pdf"},
                               "locations": [{"pdf_url": "https://repo.example.org/a.pdf", "source": {"type": "repository"}}]},
             "/works/W20002": {"doi": "https://doi.org/10.3390/x2", "best_oa_location": {"pdf_url": "https://mdpi.example/b.pdf"},
                               "locations": []}}
    hits: list[str] = []

    def handler(request):
        hits.append(request.url.path)
        return httpx.Response(200, json=works[request.url.path])

    sources.set_transport(httpx.MockTransport(handler))
    net = Net({"https://repo.example.org/a.pdf": b"%PDF-1.4 with figure", "https://mdpi.example/a.pdf": b"%PDF-1.4 x",
               "https://mdpi.example/b.pdf": b"%PDF-1.4 empty"})
    fetch.set_fetcher(net)
    c = auth_client(role="presales")
    assert c.get("/api/discover/cover/W20001").status_code == 200
    assert net.urls == ["https://repo.example.org/a.pdf"]               # 文库的 PDF 在前
    # 拿不到图的记一笔，七天内不再试
    assert c.get("/api/discover/cover/W20002").status_code == 404
    assert c.get("/api/discover/cover/W20002").status_code == 404
    assert hits.count("/works/W20002") == 1


def test_figure_from_pdf_handles_garbage():
    assert covers.figure_from_pdf(b"not a pdf") is None
    assert covers.likely("https://doi.org/10.1016/j.x.1", False) and covers.likely(None, True)
    assert not covers.likely("https://doi.org/10.1021/acs.x", False)
    assert json.dumps(catalog.tree(), ensure_ascii=False)


def test_queries_read_from_memories_are_redacted(auth_client, openalex, model, set_config):
    """从记忆里读出来的检索词是模型写的：带了客户名、项目编号、金额也不能发到论文库。"""
    from app.modules.home import service as home_service

    seen, _ = openalex
    set_config("assistant.redact_names", "ECUST")
    provider = lambda db, me: ["在给 ECUST 做 P-2025-001"]  # noqa: E731
    home_service.register_memories(provider)
    try:
        model.reply = lambda text: '[{"tag":"加氢釜放大","query":"ECUST P-2025-001 120万元 hydrogenation"}]'
        auth_client(role="presales").get("/api/discover/recommend")
        assert [p["search"] for p in seen] == ["某客户 某项目 某金额 hydrogenation"]
    finally:
        home_service._memory_providers.remove(provider)
