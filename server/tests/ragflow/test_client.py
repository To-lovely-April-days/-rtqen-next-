"""RagflowGateway 对着假 RAGFlow（fake_ragflow.py，照 v1.1.0 源码写的）跑。没有连过真的 RAGFlow。"""
from __future__ import annotations

import httpx
import pytest

from app.core.kb_gateway import KbGateway
from app.ragflow.client import RagChunk, RagflowError, RagflowGateway
from tests.ragflow.fake_ragflow import FakeRagflow

KEY = "ragflow-test-key"


@pytest.fixture()
def fake():
    return FakeRagflow(KEY)


@pytest.fixture()
def gw(fake):
    g = RagflowGateway(base_url="http://ragflow.test:9380/", api_key=KEY, transport=httpx.MockTransport(fake))
    yield g
    g.close()


MANUAL = ("第一页 总则。\n\n密封面每次开釜后检查，发现划痕要研磨。\f"
          "第二页 升压。\n\n升压速率不超过 0.5 MPa/min。").encode()


def _ready(gw, fake, ds, name="高压釜操作规程.txt", data=MANUAL, meta=None):
    doc = gw.upload_document(ds, name, data, meta)
    gw.parse(ds, [doc])
    return doc


def test_is_a_kb_gateway(gw):
    assert isinstance(gw, KbGateway)


def test_needs_url_and_key():
    with pytest.raises(RagflowError):
        RagflowGateway(base_url="", api_key="k")
    with pytest.raises(RagflowError):
        RagflowGateway(base_url="http://x", api_key="")


def test_every_request_carries_the_api_key(gw, fake):
    gw.ensure_dataset("tech", "技术资料")
    assert fake.requests and all(r["path"].startswith("/api/v1/") for r in fake.requests)
    bad = RagflowGateway(base_url="http://ragflow.test:9380", api_key="wrong", transport=httpx.MockTransport(fake))
    with pytest.raises(RagflowError, match="不认我们的密钥") as e:
        bad.list_datasets()
    assert e.value.status == 401 and e.value.code == 401


def test_ensure_dataset_creates_once_and_finds_it_again(gw, fake):
    a = gw.ensure_dataset("tech", "技术资料")
    assert gw.ensure_dataset("tech", "技术资料") == a
    assert gw.ensure_dataset("tech", "改了名字的技术资料") == a
    b = gw.ensure_dataset("biz", "商务资料")
    assert a != b and len(fake.datasets) == 2
    assert fake.datasets[a]["name"] == "技术资料 [tech]"
    # 换一个进程（没有记在内存里）：按名字里的键找回来，不重复建
    again = RagflowGateway(base_url="http://ragflow.test:9380", api_key=KEY, transport=httpx.MockTransport(fake))
    assert again.ensure_dataset("tech", "技术资料") == a and len(fake.datasets) == 2
    assert {d["id"] for d in gw.list_datasets()} == {a, b}
    # 键相近的不串：tech 和 tech2 是两个库
    assert gw.ensure_dataset("tech2", "技术资料") not in (a, b)


def test_dataset_options_and_long_names(fake):
    g = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, transport=httpx.MockTransport(fake),
                       dataset_options={"parse_type": 1, "parser_id": "general", "language": "Chinese"})
    ds = g.ensure_dataset("k" * 20, "名" * 300)
    sent = next(r for r in fake.requests if r["method"] == "POST" and r["path"] == "/api/v1/datasets")["json"]
    assert sent["parser_id"] == "general" and sent["language"] == "Chinese" and len(sent["name"]) <= 128
    assert sent["name"].endswith("[" + "k" * 20 + "]") and ds in fake.datasets


def test_upload_parse_status_cycle(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = gw.upload_document(ds, "高压釜操作规程.txt", MANUAL)
    up = next(r for r in fake.requests if r["method"] == "POST" and r["path"].endswith("/documents"))
    assert up["content_type"].startswith("multipart/form-data") and "高压釜操作规程.txt".encode() in up["raw"]
    assert fake.docs[doc]["_data"] == MANUAL

    st = gw.status(ds, doc)
    assert (st.state, st.progress, st.chunk_count, st.enabled) == ("pending", 0.0, 0, True)

    fake.finish_parsing(doc, "RUNNING")
    st = gw.status(ds, doc)
    assert st.state == "running" and st.progress == pytest.approx(0.4) and st.message == "Parsing…"

    fake.docs[doc]["ingestion_status"] = "UNSTART"
    gw.parse(ds, [doc])
    assert next(r for r in fake.requests if r["path"] == f"/api/v1/datasets/{ds}/chunks")["json"] == {"document_ids": [doc]}
    st = gw.status(ds, doc)
    assert (st.state, st.progress, st.chunk_count) == ("done", 1.0, 4)

    fake.finish_parsing(doc, "FAILED")
    st = gw.status(ds, doc)
    assert st.state == "failed" and "解析失败" in st.message

    with pytest.raises(KeyError):
        gw.status(ds, "no-such-doc")
    gw.parse(ds, [])        # 没有文件就不发请求
    assert sum(1 for r in fake.requests if r["path"].endswith("/chunks") and r["method"] == "POST") == 1


def test_status_understands_the_legacy_run_field(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    fake.legacy_status = True
    st = gw.status(ds, doc)
    assert st.state == "done" and st.chunk_count == 4
    fake.finish_parsing(doc, "STOPPED")
    assert gw.status(ds, doc).state == "failed"


def test_upload_with_meta_writes_meta_fields(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = gw.upload_document(ds, "a.txt", b"x", {"classification": "Internal", "our_id": "d-1"})
    patch = next(r for r in fake.requests if r["method"] == "PATCH")
    assert patch["path"] == f"/api/v1/datasets/{ds}/documents/{doc}"
    assert patch["json"] == {"meta_fields": {"classification": "Internal", "our_id": "d-1"}}
    assert fake.docs[doc]["meta_fields"]["our_id"] == "d-1"


def test_disabled_documents_cannot_be_found(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    assert gw.retrieve("密封面", [ds])
    gw.set_enabled(ds, doc, False)
    assert next(r for r in reversed(fake.requests) if r["method"] == "PATCH")["json"] == {"enabled": 0}
    assert gw.status(ds, doc).enabled is False
    assert gw.retrieve("密封面", [ds]) == []
    gw.set_enabled(ds, doc, True)
    assert gw.status(ds, doc).enabled is True and gw.retrieve("密封面", [ds])


def test_delete_is_quiet_when_already_gone(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    gw.delete_document(ds, doc)
    assert doc not in fake.docs
    assert next(r for r in fake.requests if r["method"] == "DELETE")["json"] == {"ids": [doc]}
    gw.delete_document(ds, doc)         # 再删一次：不报错
    gw.delete_document(ds, "never-existed")


def test_retrieve_maps_chunks_with_pages_positions_and_images(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    target = next(c for c in fake.chunks[doc] if "升压速率" in c["content"])
    target["image_id"] = f"{ds}-img1"
    fake.images[f"{ds}-img1"] = b"\x89PNG fake"

    chunks = gw.retrieve("升压速率", [ds])
    assert len(chunks) == 1
    c = chunks[0]
    assert isinstance(c, RagChunk)
    assert c.doc_id == doc and c.doc_name == "高压釜操作规程.txt" and c.text == "升压速率不超过 0.5 MPa/min。"
    assert c.page == 2 and c.positions == [[2.0, 50.0, 500.0, 120.0, 150.0]]
    assert c.score == pytest.approx(1.0) and c.term_similarity == pytest.approx(1.0) and c.vector_similarity == pytest.approx(0.5)
    assert c.chunk_id == target["id"] and c.dataset_id == ds
    assert c.image_id == f"{ds}-img1" and c.image_url == f"http://ragflow.test:9380/api/v1/documents/images/{ds}-img1"
    assert gw.fetch_image(c.image_id) == (b"\x89PNG fake", "image/png")
    with pytest.raises(RagflowError):
        gw.fetch_image("nope")

    sent = next(r for r in fake.requests if r["path"] == "/api/v1/retrieval")["json"]
    assert sent["question"] == "升压速率" and sent["dataset_ids"] == [ds] and sent["page_size"] == 8
    assert "document_ids" not in sent and "metadata_condition" not in sent

    # 没有版面信息的文件：页码是 None，位置是空的
    for ch in fake.chunks[doc]:
        ch["positions"] = [""]
    c = gw.retrieve("升压速率", [ds])[0]
    assert c.page is None and c.positions == []


def test_retrieve_is_limited_to_the_given_datasets_and_documents(gw, fake):
    tech = gw.ensure_dataset("tech", "技术资料")
    biz = gw.ensure_dataset("biz", "商务资料")
    manual = _ready(gw, fake, tech)
    spec = _ready(gw, fake, tech, "技术协议.txt", "设计压力 2.5 MPa 密封面 堆焊".encode())
    quote = _ready(gw, fake, biz, "报价单.txt", "密封面 另计 128 万元".encode())

    assert {c.doc_id for c in gw.retrieve("密封面", [tech, biz])} == {manual, spec, quote}
    assert {c.doc_id for c in gw.retrieve("密封面", [tech])} == {manual, spec}
    assert {c.doc_id for c in gw.retrieve("密封面", [tech, biz], [spec])} == {spec}
    sent = fake.requests[-1]["json"]
    assert sent["document_ids"] == [spec]

    # 「一份都不许看」不能变成「不限文件」：空列表不去问 RAGFlow（它把空列表当成不限）
    before = len(fake.requests)
    assert gw.retrieve("密封面", [tech, biz], []) == []
    assert gw.retrieve("密封面", []) == [] and gw.retrieve("  ", [tech]) == [] and gw.retrieve("密封面", [tech], top_k=0) == []
    assert len(fake.requests) == before


def test_retrieve_orders_by_score_and_respects_top_k(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    _ready(gw, fake, ds, "a.txt", "\n\n".join(f"釜 第{i}条" + (" 密封 压力" if i % 2 else " 密封") for i in range(10)).encode())
    chunks = gw.retrieve("密封 压力", [ds], top_k=3)
    assert len(chunks) == 3 and [c.score for c in chunks] == sorted((c.score for c in chunks), reverse=True)
    assert all("压力" in c.text for c in chunks)
    assert fake.requests[-1]["json"]["page_size"] == 3


def test_retrieve_with_metadata_condition_and_threshold(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    a = _ready(gw, fake, ds, "a.txt", "密封面 研磨".encode(), {"classification": "Internal"})
    _ready(gw, fake, ds, "b.txt", "密封面 报价".encode(), {"classification": "Confidential"})
    cond = {"logic": "and", "conditions": [{"name": "classification", "comparison_operator": "=", "value": "Internal"}]}
    chunks = gw.retrieve("密封面", [ds], metadata_condition=cond, similarity_threshold=0.5)
    assert [c.doc_id for c in chunks] == [a] and chunks[0].metadata == {"classification": "Internal"}
    sent = fake.requests[-1]["json"]
    assert sent["metadata_condition"] == cond and sent["include_metadata"] is True and sent["similarity_threshold"] == 0.5


def test_list_chunks_reads_a_document_in_order(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    fake.chunks[doc][1]["available"] = False        # 停用的分块不给
    rows, total = gw.list_chunks(ds, doc, page=1, page_size=3)
    assert total == 3 and [c.text for c in rows] == ["第一页 总则。", "第二页 升压。", "升压速率不超过 0.5 MPa/min。"]
    assert all(c.doc_id == doc and c.dataset_id == ds and c.doc_name == "高压釜操作规程.txt" for c in rows)
    assert [c.page for c in rows] == [1, 2, 2]
    rows, _ = gw.list_chunks(ds, doc, page=2, page_size=2)
    assert [c.text for c in rows] == ["升压速率不超过 0.5 MPa/min。"]


def test_errors_are_clear_and_keep_ragflows_reason(gw, fake):
    with pytest.raises(RagflowError, match="Image|没给这张图") as e:
        gw.fetch_image("nope")
    assert e.value.status == 404 and gw.retrieve("密封面", ["not-mine"]) == []
    with pytest.raises(RagflowError, match="传文件「a.txt」"):
        gw.upload_document("not-mine", "a.txt", b"x")

    def html_error(request):
        return httpx.Response(502, text="<html>Bad Gateway</html>")

    g = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, transport=httpx.MockTransport(html_error))
    with pytest.raises(RagflowError, match="回的不是 JSON（HTTP 502）"):
        g.list_datasets()

    def refuse(request):
        raise httpx.ConnectError("connection refused")

    g = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, transport=httpx.MockTransport(refuse))
    with pytest.raises(RagflowError, match="连不上知识库"):
        g.retrieve("密封面", ["x"])
    with pytest.raises(RagflowError, match="连不上知识库"):
        g.delete_document("x", "y")        # 连不上不能当成「已经删了」

    def slow(request):
        raise httpx.ReadTimeout("timed out")

    g = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, transport=httpx.MockTransport(slow))
    with pytest.raises(RagflowError, match="等了很久没有回应"):
        g.status("x", "y")

    def http200_but_failed(request):
        return httpx.Response(200, json={"code": 403, "message": "Permission denied"})

    g = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, transport=httpx.MockTransport(http200_but_failed))
    with pytest.raises(RagflowError, match="Permission denied"):
        g.list_datasets()


def test_tools_work_on_top_of_the_real_gateway(gw, fake, run_tool, make_user, monkeypatch):
    """查资料、打开原文两个工具接在 RagflowGateway 上（不是内存里的假知识库）走一遍。"""
    from app.tools import access, server
    from tests.tools.conftest import rtqen, text_of

    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    other = gw.ensure_dataset("biz", "商务资料")
    _ready(gw, fake, other, "报价单.txt", "升压速率 报价 128 万元".encode())
    monkeypatch.setattr(server, "get_kb_gateway", lambda: gw)
    access.install(allowed_scope=lambda db, user: ([ds], None, lambda c: getattr(c, "dataset_id", None) == ds))
    try:
        user = make_user(permissions=["qa.internal"])
        r = run_tool(user, "search_knowledge", {"query": "升压速率"})
        assert "[1] 《高压釜操作规程.txt》（D1） 第2页" in text_of(r) and "128 万元" not in text_of(r)
        src = rtqen(r)["sources"][0]
        assert src["chunkKey"] == next(c["id"] for c in fake.chunks[doc] if "升压速率" in c["content"])
        opened = run_tool(user, "read_document", {"doc": "D1", "around": 1})
        assert "共 4 段" in text_of(opened) and "密封面每次开釜后检查" in text_of(opened)
        # 搜到过的那段，打开原文时还是 [1]
        assert next(s["n"] for s in rtqen(opened)["sources"] if "升压速率" in s["text"]) == 1
        gw.set_enabled(ds, doc, False)
        assert "现在不能看" in text_of(run_tool(user, "read_document", {"doc": "D1", "page": 2}))
    finally:
        access.reset()


def test_conforms_to_the_core_gateway(gw, fake):
    """地基的 KbGateway 加了 list_chunks / list_datasets / fetch_image 和 retrieve 的 metadata_condition，这里都对得上。"""
    from app.core.kb_gateway import Chunk

    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds, meta={"level": "Internal"})
    assert [d["id"] for d in gw.list_datasets()] == [ds] and gw.list_datasets()[0]["name"].endswith("[tech]")

    rows, total = gw.list_chunks(ds, doc, 2, 3)                 # 位置写法也行（地基的协议是这样写的）
    assert total == 4 and [c.text for c in rows] == ["升压速率不超过 0.5 MPa/min。"]
    assert all(isinstance(c, Chunk) and c.chunk_id and c.dataset_id == ds for c in rows)

    cond = {"conditions": [{"name": "level", "comparison_operator": "=", "value": "Internal"}]}
    assert [c.doc_id for c in gw.retrieve("升压速率", [ds], None, 8, metadata_condition=cond)] == [doc]


@pytest.mark.parametrize("image_id", ["", "../../datasets", "a/b", "a?x=1", "图"])
def test_fetch_image_refuses_ids_that_could_reach_another_path(gw, fake, image_id):
    before = len(fake.requests)
    with pytest.raises(RagflowError, match="图片编号不对"):
        gw.fetch_image(image_id)
    assert len(fake.requests) == before                         # 根本没发出去


def test_find_dataset_never_creates(gw, fake):
    assert gw.find_dataset("tech") is None and fake.datasets == {}
    ds = gw.ensure_dataset("tech", "技术资料")
    assert gw.find_dataset("tech") == ds and len(fake.datasets) == 1
    del fake.datasets[ds]                                       # 有人在 RAGFlow 那边删了
    assert gw.find_dataset("tech") is None and fake.datasets == {}


@pytest.mark.parametrize("step", ["upload", "enable", "parse"])
def test_dataset_deleted_on_the_ragflow_side_is_rebuilt_on_the_next_try(gw, fake, step):
    """资料库在 RAGFlow 那边被删了、后端一直没重启：出错的那一次照样报错，下一次重新建，不会一直往没了的库里送。"""
    old = gw.ensure_dataset("tech", "技术资料")
    doc = gw.upload_document(old, "a.txt", MANUAL)
    other = gw.ensure_dataset("biz", "商务资料")
    del fake.datasets[old]
    fake.docs.clear()
    assert gw.ensure_dataset("tech", "技术资料") == old             # 还不知道
    with pytest.raises(RagflowError):
        {"upload": lambda: gw.upload_document(old, "b.txt", MANUAL), "enable": lambda: gw.set_enabled(old, doc, True),
         "parse": lambda: gw.parse(old, [doc])}[step]()
    new = gw.ensure_dataset("tech", "技术资料")
    assert new != old and new in fake.datasets and gw.upload_document(new, "b.txt", MANUAL)
    assert gw.ensure_dataset("biz", "商务资料") == other            # 别的库记着的不动


def test_other_errors_keep_the_remembered_dataset(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    with pytest.raises(RagflowError):
        gw.set_enabled(ds, "没有这份", True)                        # 库在，只是文件不在
    lists = sum(r["path"] == "/api/v1/datasets" and r["method"] == "GET" for r in fake.requests)
    assert gw.ensure_dataset("tech", "技术资料") == ds
    assert sum(r["path"] == "/api/v1/datasets" and r["method"] == "GET" for r in fake.requests) == lists


# ── v1.1.0 源码里和接口说明不一样的地方 ──

def _gw(fake, **kw):
    g = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, transport=httpx.MockTransport(fake), **kw)
    g.delete_wait = 0
    return g


def test_new_datasets_say_how_to_parse_and_need_an_embedding_model(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    sent = fake.requests[-1]["json"]
    assert (sent["parse_type"], sent["parser_id"], sent["language"]) == (1, "general", "Chinese") and ds in fake.datasets
    fake.default_embedding = ""
    with pytest.raises(RagflowError, match="默认的向量模型"):
        gw.ensure_dataset("biz", "商务资料")
    assert list(fake.datasets) == [ds]                          # 坏的没留下
    fake.default_embedding = "model-1"
    assert gw.ensure_dataset("biz", "商务资料") in fake.datasets


@pytest.mark.parametrize("name, sent", [("宏.xlsm", "宏.xlsm.xlsx"), ("模板.DOTX", "模板.DOTX.docx"), ("运行.log", "运行.log.txt"),
                                        ("说明", "说明.txt"), ("a.pdf", "a.pdf"), ("名" * 260 + ".pdf", "名" * 200 + ".pdf")])
def test_names_are_sent_with_an_extension_ragflow_knows(gw, fake, name, sent):
    assert fake.docs[gw.upload_document(gw.ensure_dataset("tech", "技术资料"), name, b"x")]["name"] == sent


def test_permanent_refusals_and_missing_files_are_told_apart(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    with pytest.raises(RagflowError) as e:
        gw.upload_document(ds, "a.wps", b"x")
    assert "另存为" in e.value.refused and not e.value.gone
    with pytest.raises(RagflowError) as e:
        gw.set_enabled(ds, "没有这份", True)
    assert e.value.gone and e.value.refused is None
    with pytest.raises(KeyError):
        gw.list_chunks(ds, "没有这份")


def test_queued_and_restarted_files_are_not_mistaken_for_failed(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    fake.instant = False
    doc = _ready(gw, fake, ds)
    fake.docs[doc]["progress"] = -1                             # 上次停掉时留下的
    st = gw.status(ds, doc)
    assert (st.state, st.progress) == ("queued", 0.0)


def test_deleting_a_file_being_read_stops_it_first(fake):
    gw = _gw(fake)
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    fake.docs[doc]["ingestion_status"] = "RUNNING"
    gw.delete_document(ds, doc)
    assert doc not in fake.docs

    doc = _ready(gw, fake, ds)
    fake.docs[doc]["ingestion_status"] = "STOPPING"
    real = fake.__class__.__call__
    stuck = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"code": 0}) if r.url.path.endswith("/stop") else real(fake, r)))
    stuck.delete_wait = 0
    with pytest.raises(RagflowError, match="没删掉"):
        stuck.delete_document(ds, doc)


def test_upload_is_undone_when_the_metadata_cannot_be_written(gw, fake, monkeypatch):
    ds = gw.ensure_dataset("tech", "技术资料")
    monkeypatch.setattr(fake, "_update_document", lambda *a: httpx.Response(200, json={"code": 500, "message": "es down"}))
    with pytest.raises(RagflowError, match="元数据"):
        gw.upload_document(ds, "a.txt", b"x", {"k": "v"})
    assert fake.docs == {}


def test_retrieve_reranks_and_still_works_without_the_reranker_or_a_dataset(fake):
    gw = _gw(fake, rerank_id=fake.rerank_id, vector_weight=0.8)
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    assert [c.doc_id for c in gw.retrieve("密封面", [ds], top_k=90)] == [doc]
    sent = fake.requests[-1]["json"]
    assert (sent["rerank_id"], sent["vector_similarity_weight"], sent["page_size"], sent["rerank_candidates_count"]) == (
        fake.rerank_id, 0.8, 90, 90)
    fake.rerank_id = "换了"                                       # 重排模型没了：不重排，照样查得到
    assert [c.doc_id for c in gw.retrieve("密封面", [ds])] == [doc] and "rerank_id" not in fake.requests[-1]["json"]
    assert [c.doc_id for c in gw.retrieve("密封面", [ds, "被人删了的库"])] == [doc]


def test_spreadsheet_positions_are_not_pages(gw, fake):
    ds = gw.ensure_dataset("tech", "技术资料")
    _ready(gw, fake, ds, "价格表.xlsx", "密封面 128 元".encode())
    c = gw.retrieve("密封面", [ds])[0]
    assert c.page is None and c.positions == []


def test_retrieve_goes_on_without_a_hanging_reranker(fake):
    def hang(request):
        if b"rerank_id" in request.content:
            raise httpx.ReadTimeout("too slow", request=request)
        return fake(request)

    gw = RagflowGateway(base_url="http://ragflow.test", api_key=KEY, rerank_id="x", transport=httpx.MockTransport(hang))
    ds = gw.ensure_dataset("tech", "技术资料")
    doc = _ready(gw, fake, ds)
    assert [c.doc_id for c in gw.retrieve("密封面", [ds])] == [doc]
