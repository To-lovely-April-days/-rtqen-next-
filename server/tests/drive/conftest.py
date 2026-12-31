"""资料夹这块测试共用的东西。组织架构、临时目录这些沿用资料那块的。"""
from __future__ import annotations

import pytest

from tests.documents.conftest import (  # noqa: F401  这些是 fixture，引进来这个文件夹下才用得上
    _kb, files_root, kbs, make_dept, me_of, org, other_company, set_head,
)


@pytest.fixture(autouse=True)
def _no_vocab_source():
    """每个用例开始和结束都把词表来源拿掉，互不影响。"""
    from app.modules.drive import vocab

    vocab.register_source(None)
    yield
    vocab.register_source(None)


def put(client, name: str = "说明.txt", text: str = "反应釜搅拌转速设定", **form):
    """往资料夹里传一份文字文件，返回接口回的那一行（没成功直接断言失败）。"""
    r = put_raw(client, name, text, **form)
    assert r.status_code == 200, r.text
    return r.json()


def put_raw(client, name: str = "说明.txt", text: str = "反应釜搅拌转速设定", **form):
    data = {k: v for k, v in form.items() if v is not None}
    return client.post("/api/drive/files", files={"file": (name, text.encode("utf-8"), "text/plain")}, data=data)


def mkdir(client, name: str, parent: str | None = None) -> str:
    r = client.post("/api/drive/folders", json={"name": name, "parentId": parent})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def items(client, owner_id, folder: str | None = None, q: str | None = None) -> dict:
    params = {k: v for k, v in {"folderId": folder, "q": q}.items() if v is not None}
    r = client.get(f"/api/drive/{owner_id}/items", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def names(listing: dict) -> list[str]:
    return sorted(f["fileName"] for f in listing["files"])
