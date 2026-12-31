"""模板库管到 make_ppt：上传的能用、停用的用不了。整个 make_ppt 走一遍，沙箱、office、模型是假的。"""
import json
import logging

import httpx
import pytest

from app.core import db as core_db
from app.modules.ppt_templates import router, service, worker
from app.modules.ppt_templates.models import PptTemplate
from app.tools import ppt
from app.tools import services
from tests.tools.conftest import attachments, rtqen, run_tool, text_of  # noqa: F401 借用工具那边的 fixture
from tests.tools.test_ppt import PAGES, Deck

HOOKED = callable(getattr(ppt, "register_templates", None))


class TemplateDeck(Deck):
    """多认一样：套模板文件（htppt.build），记下交过来的是哪个文件。"""

    def __init__(self) -> None:
        super().__init__()
        self.files: list[str] = []

    def _run(self, body):
        if "htppt.build" not in body["code"]:
            return super()._run(body)
        self.codes.append(body["code"])
        self.files += [f["data"] for f in body["inputs"] if f["name"] == "__template.pptx"]
        return {**super()._run({**body, "code": "htdeck.build"}), "stdout": json.dumps({"slides": 3})}


@pytest.fixture()
def deck(set_config, tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "files_root", str(tmp_path / "files"))
    set_config("ppt.template_dir", str(tmp_path / "none"))
    set_config("assistant.file.pptx", "on")
    set_config("model.chat.url", "http://model.internal/v1")
    fake = TemplateDeck()
    services.http_transport = httpx.MockTransport(fake)
    yield fake
    services.http_transport = None


@pytest.fixture()
def started(app, monkeypatch):
    """跑这一块的启停钩子（TestClient 不进 with 时不会跑），但不起导入线程。"""
    monkeypatch.setattr(worker, "start", lambda: None)

    def go():
        router.on_startup(app)
    yield go
    router.on_shutdown(app)


def _library(tmp_path):
    """库里：停用的自由设计，和一套传好的公司模板。"""
    with core_db.session_scope() as s:
        own = service.OWN_ONES[0]
        s.add(PptTemplate(id=service.built_in_id(own.slug), slug=own.slug, name=own.name, tags=own.tags, built_in=True, enabled=False,
                          source="", license=service.OWN, status="ready", slides=6, page_types="cover", previews=0,
                          created_at=service.utcnow()))
        row = PptTemplate(id=service.uuid.uuid4(), slug="u-1", name="公司模板", tags="商务", built_in=False, enabled=True,
                          source=service.OWN, license=service.OWN, status="ready", slides=12, page_types="cover,list,end",
                          previews=0, created_at=service.utcnow())
        row.file_key = service.get_storage().save(b"PKmine", "ppt-templates/mine.pptx")[0]
        s.add(row)


def _check(run_tool, user, deck):  # noqa: F811
    import base64

    r = run_tool(user, "make_ppt", {"file_name": "甲", "template": "公司模板", "pages": PAGES})
    assert not r.is_error, text_of(r)
    assert rtqen(r)["cards"][0]["template"]["name"] == "公司模板"
    assert [base64.b64decode(f) for f in deck.files] == [b"PKmine"]
    # 自由设计停用了：不写模板时不再默认用它，点名也不给
    for args in ({}, {"template": "自由设计"}):
        r = run_tool(user, "make_ppt", {"file_name": "乙", "pages": PAGES, **args})
        assert not r.is_error and rtqen(r)["cards"][0]["template"]["name"] != "自由设计"
    assert deck.model_calls == []


@pytest.mark.xfail(not HOOKED, strict=True, reason="app/tools/ppt.py 还没有 register_templates，模板库的清单到不了 make_ppt")
def test_make_ppt_follows_the_library(run_tool, attachments, deck, started, make_user, tmp_path):  # noqa: F811
    _library(tmp_path)
    started()
    _check(run_tool, make_user(), deck)


def test_make_ppt_follows_the_library_once_the_hook_exists(run_tool, attachments, deck, started, make_user, tmp_path, monkeypatch):  # noqa: F811
    """工具那边的口照约定补上以后就通（这里先替它补一个，只证明这一块的一半是好的）。"""
    old = ppt.templates
    source = {"fn": None}
    monkeypatch.setattr(ppt, "register_templates", lambda fn: source.update(fn=fn), raising=False)
    monkeypatch.setattr(ppt, "templates", lambda db: source["fn"](db) if source["fn"] else old(db))
    _library(tmp_path)
    started()
    _check(run_tool, make_user(), deck)
    router.on_shutdown(None)
    assert source["fn"] is None


def test_missing_hook_is_logged(started, monkeypatch, caplog):
    monkeypatch.delattr(ppt, "register_templates", raising=False)
    with caplog.at_level(logging.WARNING, "rtqen.ppt_templates"):
        started()
    assert "停用的模板也还会被用到" in caplog.text


def test_missing_template_folder_is_logged(deck, db, tmp_path, set_config, caplog):
    with caplog.at_level(logging.WARNING, "rtqen.ppt_templates"):
        service.import_built_in(db)
    assert "目录没挂进容器" in caplog.text and str(tmp_path / "none") in caplog.text
    d = tmp_path / "tpl"
    d.mkdir()
    (d / "templates.json").write_text(json.dumps({"templates": [{"id": "blue", "file": "blue.pptx"}]}), encoding="utf-8")
    set_config("ppt.template_dir", str(d))
    db.expire_all()
    caplog.clear()
    with caplog.at_level(logging.WARNING, "rtqen.ppt_templates"):
        service.import_built_in(db)
    assert "缺 1 个文件" in caplog.text and "blue.pptx" in caplog.text
