"""故障案例测试共用的东西。"""
from __future__ import annotations

import pytest

from app.core import db as core_db


@pytest.fixture(autouse=True)
def _clean(kb, monkeypatch):
    """每个用例：假知识库清空；不连总部（要连的用例自己换假的传输层）；默认不是总部。"""
    from app.core.config import settings
    from app.modules.cases import service

    monkeypatch.setattr(service, "http_transport", None)
    monkeypatch.setattr(settings, "node_is_headquarters", False)
    yield


@pytest.fixture()
def as_hq(monkeypatch):
    """把这一套当成总部。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "node_is_headquarters", True)


def body(**over):
    b = {"deviceModel": "CJF-5L", "alarmCode": "E-17", "phenomenon": "搅拌电机过载停机", "causeAnalysis": "磁力耦合卡滞",
         "steps": "1. 泄压\n2. 清洗", "spareParts": "轴承一套", "result": "已解决"}
    b.update(over)
    return b


def new_case(client, **over) -> str:
    r = client.post("/api/cases", json=body(**over))
    assert r.status_code == 200, r.text
    return r.json()["id"]


def case_row(case_id):
    import uuid

    from app.modules.cases.models import FaultCase

    with core_db.session_scope() as s:
        c = s.get(FaultCase, uuid.UUID(str(case_id)))
        if c is not None:
            s.expunge(c)
        return c
