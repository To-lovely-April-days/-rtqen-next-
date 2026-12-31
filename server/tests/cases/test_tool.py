"""给助手用的「查故障案例」工具：谁能用、查到什么、别家公司的查不到。"""
from __future__ import annotations

import time
import uuid

import pytest

from app.core import db as core_db
from app.core.identity import issue_tool_token
from app.modules.cases import kbpush
from tests.cases.conftest import new_case


@pytest.fixture()
def run_tool(app):
    """不走网络，按工具入口里的路子调一次工具（认人、查权限、查参数都照走）。"""
    from app.tools import server
    from app.tools.registry import registry

    registry.clear()

    def _run(user, name: str, args: dict | None = None, session: str = "s1"):
        token = issue_tool_token(user, session)
        return server._call_sync(name, dict(args or {}), f"Bearer {token}", f"t-{time.monotonic_ns()}", None)

    yield _run
    registry.clear()


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def test_tool_is_only_offered_to_people_who_can_read_cases(app, make_user, db):
    from app.core.deps import build_current_user
    from app.tools.base import TOOLS, tool_allowed

    spec = TOOLS["search_cases"]

    def offered(**kw) -> bool:
        me = build_current_user(db, make_user(**kw).id, check_session=False)
        return tool_allowed(spec, me, db)

    assert offered(role="aftersales") and offered(role="presales")
    assert not offered(role="purchasing")                         # 没有 case.read
    assert not offered(role="customer", kind="Customer")
    assert not offered(permissions=["case.read", "customer.self"], kind="Customer")


def test_search_cases_finds_own_cases_by_field_and_by_meaning(auth_client, run_tool, kb):
    c = auth_client(role="aftersales")
    a = new_case(c, deviceModel="CJF-5L", alarmCode="E-17", phenomenon="搅拌电机过载停机", causeAnalysis="磁力耦合卡滞")
    new_case(c, deviceModel="GSH-2L", alarmCode="E-03", phenomenon="压力表无读数", causeAnalysis="引压管堵塞")
    row = c.get(f"/api/cases/{a}").json()

    r = run_tool(c.user, "search_cases", {"query": "搅拌电机过载"})
    text = text_of(r)
    assert not r.is_error and f"【故障案例 {row['caseNo']}】" in text and "磁力耦合卡滞" in text
    assert "引压管堵塞" not in text

    text = text_of(run_tool(c.user, "search_cases", {"device_model": "GSH", "alarm_code": "E-03"}))
    assert "引压管堵塞" in text and "磁力耦合卡滞" not in text

    # 库里的字对不上、知识库按意思能对上的（这里的假知识库按词对）
    text = text_of(run_tool(c.user, "search_cases", {"query": "电机 卡滞"}))
    assert "磁力耦合卡滞" in text

    assert "没有查到" in text_of(run_tool(c.user, "search_cases", {"query": "冷凝器结垢"}))
    assert "至少给一个" in text_of(run_tool(c.user, "search_cases", {}))


def test_search_cases_never_shows_another_companys_cases(auth_client, make_user, login_as, run_tool, kb, monkeypatch):
    from app.core.kb_gateway import Chunk
    from app.modules.accounts.models import Company

    mine = auth_client(role="aftersales")
    with core_db.session_scope() as s:
        other = Company(id=uuid.uuid4(), code="OT", name="另一家公司", short_name="另一家")
        s.add(other)
        other_id = other.id
    make_user("other_after", role="aftersales", company_id=other_id)
    theirs = login_as("other_after")
    secret = new_case(theirs, phenomenon="搅拌电机过载停机", causeAnalysis="另一家公司的内部判断")
    new_case(mine, phenomenon="搅拌电机过载停机", causeAnalysis="本公司的判断")

    text = text_of(run_tool(mine.user, "search_cases", {"query": "搅拌电机过载停机"}))
    assert "本公司的判断" in text and "另一家公司的内部判断" not in text

    # 两家各有各的库
    keys = {d["key"] for d in kb.datasets.values()}
    assert keys == {kbpush.local_key(mine.user.company_id), kbpush.local_key(other_id)}

    # 就算知识库串了库、把别家的那份也回过来：按库里的行核一遍，丢掉
    from tests.cases.conftest import case_row

    leaked = case_row(secret)
    real = kb.retrieve
    monkeypatch.setattr(kb, "retrieve", lambda q, ds, docs=None, top_k=8, **k: real(q, ds, docs, top_k) + [
        Chunk(doc_id=leaked.kb_doc_id, doc_name="x.txt", text="另一家公司的内部判断", dataset_id=ds[0])])
    text = text_of(run_tool(mine.user, "search_cases", {"query": "搅拌电机过载停机"}, session="s2"))
    assert "另一家公司的内部判断" not in text


def test_search_cases_includes_group_shared_cases(auth_client, client, set_config, monkeypatch, run_tool, kb):
    from app.core.config import settings

    monkeypatch.setattr(settings, "node_is_headquarters", True)
    set_config("sync.accept_token", "hq-accept-token-000001")
    case_id = str(uuid.uuid4())
    sent = {"caseId": case_id, "caseNo": "NJ-2026-0007", "sourceCompany": "南京公司", "submitterName": "li",
            "deviceModel": "CJF-5L", "alarmCode": "E-17", "phenomenon": "搅拌电机过载停机", "causeAnalysis": "联轴器松动",
            "steps": "1. 停机\n\n2. 紧固", "spareParts": None, "result": "已解决", "extra": None,
            "createdAt": "2026-11-02T03:04:05+00:00"}
    assert client.post("/api/sync/cases", json=sent, headers={"X-Sync-Token": "hq-accept-token-000001"}).status_code == 204
    reviewer = auth_client(role="hq_reviewer")
    user = auth_client(role="presales")

    # 还没通过：查不到（库里那一行是总部公司名下的待审件，知识库里还没有）
    text = text_of(run_tool(user.user, "search_cases", {"query": "联轴器松动"}))
    assert "集团共享" not in text
    assert reviewer.post(f"/api/review/cases/{case_id}/approve", json={}).status_code == 204
    text = text_of(run_tool(user.user, "search_cases", {"query": "联轴器 紧固"}, session="s2"))
    assert "【故障案例 NJ-2026-0007】" in text and "来源公司：南京公司" in text
    assert "1. 停机" in text and "2. 紧固" in text            # 正文在知识库里被切成两段，也整份拿回来


def test_search_cases_finds_shared_library_on_a_node_without_local_rows(auth_client, client, set_config, monkeypatch,
                                                                        run_tool, kb):
    """公司那一套库里没有带共享库编号的行，只能按名字去知识库里认集团共享库；
    真的知识库（RAGFlow）列资料库只给 id 和 name，键写在名字末尾的 [键] 里，没有 key 这一栏。"""
    from sqlalchemy import delete

    from app.core.config import settings
    from app.modules.cases.models import FaultCase

    monkeypatch.setattr(settings, "node_is_headquarters", True)
    set_config("sync.accept_token", "hq-accept-token-000001")
    case_id = str(uuid.uuid4())
    sent = {"caseId": case_id, "caseNo": "NJ-2026-0008", "sourceCompany": "南京公司", "submitterName": "li",
            "deviceModel": "CJF-5L", "alarmCode": "E-17", "phenomenon": "搅拌电机过载停机", "causeAnalysis": "联轴器松动",
            "steps": "1. 停机\n2. 紧固", "spareParts": None, "result": "已解决", "extra": None,
            "createdAt": "2026-11-02T03:04:05+00:00"}
    assert client.post("/api/sync/cases", json=sent, headers={"X-Sync-Token": "hq-accept-token-000001"}).status_code == 204
    assert auth_client(role="hq_reviewer").post(f"/api/review/cases/{case_id}/approve", json={}).status_code == 204
    user = auth_client(role="presales")

    # 变成「公司那一套」：库里没有这条案例的行，知识库是同一个
    with core_db.session_scope() as s:
        s.execute(delete(FaultCase))
    monkeypatch.setattr(settings, "node_is_headquarters", False)
    real_shape = [{"id": d["id"], "name": f"{d['name']} [{d['key']}]"} for d in kb.list_datasets()]
    assert any(d["name"].endswith(f"[{kbpush.SHARED_KEY}]") for d in real_shape)
    monkeypatch.setattr(kb, "list_datasets", lambda: real_shape)

    text = text_of(run_tool(user.user, "search_cases", {"query": "联轴器 紧固"}))
    assert "【故障案例 NJ-2026-0008】" in text and "来源公司：南京公司" in text
