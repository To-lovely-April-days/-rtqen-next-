"""运维这块测试共用的：原件目录指到临时目录、假知识库每个用例清空、对账留着的结果清掉。"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core import db as core_db


@pytest.fixture(autouse=True)
def files_root(tmp_path, monkeypatch):
    root = tmp_path / "files"
    monkeypatch.setenv("FILES_ROOT", str(root))
    return root


@pytest.fixture(autouse=True)
def _clean(kb):
    from app.modules.ops import consistency

    consistency.forget()
    yield kb
    consistency.forget()


@pytest.fixture()
def kbs(app):
    """启动时放好的三个库：{"Private": id, "Public": id, "Shared": id}。"""
    from app.modules.documents.models import KnowledgeBase

    with core_db.session_scope() as s:
        return {k.tier: k.id for k in s.scalars(select(KnowledgeBase)).all()}
