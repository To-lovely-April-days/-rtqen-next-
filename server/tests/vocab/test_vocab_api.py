"""词表的接口：谁能读、客户名单不外露、增 / 停 / 改别名、客户名单接到组织那块、出外网要隐去的词。"""
from __future__ import annotations

import pytest


@pytest.fixture()
def meta(auth_client):
    return auth_client(permissions=["meta.manage"])


def me_of(db, user):
    from app.core.deps import build_current_user
    return build_current_user(db, user.id, check_session=False)


def test_seeded_lists(admin_client):
    cats = admin_client.get("/api/vocab/doc_category").json()
    assert [c["value"] for c in cats] == ["方案", "合同", "报价", "图纸", "交付报告", "故障记录", "手册", "资料", "技术协议", "标准规范"]
    assert set(cats[0]) == {"id", "vocabKey", "value", "aliases", "isActive", "sortOrder"}
    assert cats[0]["vocabKey"] == "doc_category" and cats[0]["isActive"] is True
    devices = admin_client.get("/api/vocab/device_type").json()
    assert [d["value"] for d in devices] == ["反应釜", "光化学反应仪", "平行合成仪", "旋转蒸发仪", "真空干燥箱"]
    assert admin_client.get("/api/vocab/customer_name").json() == []
    assert admin_client.get("/api/vocab/whatever").json() == []


def test_seed_can_run_again_without_duplicates(app, db):
    from app.modules.vocab import seed
    from app.modules.vocab.models import VocabTerm

    before = db.query(VocabTerm).count()
    seed.seed(db)
    assert db.query(VocabTerm).count() == before == 15


def test_customers_cannot_read_and_only_back_office_sees_customer_list(auth_client, audit_rows):
    customer = auth_client(role="customer", kind="Customer")
    r = customer.get("/api/vocab/doc_category")
    assert r.status_code == 403 and r.json() == {"code": "FORBIDDEN", "message": "你的角色不能读取词表。本次请求已被记录。"}
    (denied,) = audit_rows("authz.denied", username=customer.user.username)
    assert denied.detail == {"path": "/api/vocab/doc_category"}
    assert customer.post("/api/vocab/customer_name/match", json={"name": "东海大学"}).status_code == 403

    presales = auth_client(role="presales")
    assert presales.get("/api/vocab/device_type").status_code == 200
    r = presales.get("/api/vocab/customer_name")
    assert r.status_code == 403 and r.json()["message"] == "客户名单只在管理后台里看。"
    assert auth_client(permissions=["corpus.manage"]).get("/api/vocab/customer_name").status_code == 200
    # 只能交资料的人读不了词表，但能核对客户名
    uploader = auth_client(permissions=["corpus.upload"])
    assert uploader.get("/api/vocab/doc_category").status_code == 403
    assert uploader.post("/api/vocab/customer_name/match", json={"name": "东海大学"}).json() == {"exact": False, "similar": []}


def test_add_disable_and_aliases(meta, auth_client, audit_rows):
    assert auth_client(role="presales").post("/api/vocab/device_type", json={"value": "搅拌器"}).status_code == 403
    r = meta.post("/api/vocab/device_type", json={"value": " 高压反应釜 ", "aliases": "高压釜, 加氢釜；高压釜"})
    assert r.status_code == 200
    term_id = r.json()["id"]
    rows = meta.get("/api/vocab/device_type").json()
    assert rows[-1] == {"id": term_id, "vocabKey": "device_type", "value": "高压反应釜", "aliases": "高压釜、加氢釜",
                        "isActive": True, "sortOrder": 5}
    dup = meta.post("/api/vocab/device_type", json={"value": "高压反应釜", "aliases": None})
    assert dup.status_code == 422 and dup.json() == {"code": "VOCAB_DUP", "message": "词表 device_type 已有取值「高压反应釜」"}
    assert meta.post("/api/vocab/device_type", json={"value": "  "}).json()["code"] == "VOCAB_VALUE"
    assert meta.post("/api/vocab/Bad-Key", json={"value": "x"}).json()["code"] == "VOCAB_KEY"

    assert meta.put(f"/api/vocab/items/{term_id}", json={"aliases": "高压釜 / HP 釜"}).status_code == 204
    assert meta.get("/api/vocab/device_type").json()[-1]["aliases"] == "高压釜、HP 釜"
    assert meta.put(f"/api/vocab/items/{term_id}", json={"aliases": None}).status_code == 204
    assert meta.get("/api/vocab/device_type").json()[-1]["aliases"] is None

    assert meta.delete(f"/api/vocab/items/{term_id}").status_code == 204
    assert meta.get("/api/vocab/device_type").json()[-1]["isActive"] is False
    # 停用过的再加一次：直接启用，不报重复、不多出一条
    again = meta.post("/api/vocab/device_type", json={"value": "高压反应釜", "aliases": None})
    assert again.status_code == 200 and again.json()["id"] == term_id
    assert meta.get("/api/vocab/device_type").json()[-1]["isActive"] is True

    missing = "00000000-0000-0000-0000-000000000001"
    assert meta.put(f"/api/vocab/items/{missing}", json={"aliases": "x"}).json()["code"] == "VOCAB_NOT_FOUND"
    assert meta.delete(f"/api/vocab/items/{missing}").json()["code"] == "VOCAB_NOT_FOUND"
    assert [a.action for a in audit_rows(username=meta.user.username) if a.action.startswith("vocab.")] == [
        "vocab.add", "vocab.aliases", "vocab.aliases", "vocab.disable", "vocab.add"]


def test_match_customer_answers_without_listing(meta, auth_client):
    for name, aliases in (("东海大学", "东大"), ("青山化工有限公司", None), ("蓝河生物科技有限公司", None)):
        meta.post("/api/vocab/customer_name", json={"value": name, "aliases": aliases})
    off = meta.post("/api/vocab/customer_name", json={"value": "青山旧厂有限公司"}).json()["id"]
    meta.delete(f"/api/vocab/items/{off}")
    staff = auth_client(role="aftersales")
    m = lambda name: staff.post("/api/vocab/customer_name/match", json={"name": name}).json()  # noqa: E731
    assert m("东海大学") == {"exact": True, "similar": []}
    assert m("东大") == {"exact": False, "similar": ["东海大学"]}
    assert m("青山") == {"exact": False, "similar": ["青山化工有限公司"]}       # 停用的不提示
    assert m("有限公司") == {"exact": False, "similar": []}
    assert staff.post("/api/vocab/customer_name/match", json={}).json() == {"exact": False, "similar": []}


def test_service_is_valid_and_values(db, meta):
    from app.modules.vocab import service

    assert service.is_valid(db, "device_type", "反应釜")
    assert not service.is_valid(db, "device_type", "不存在的")
    assert not service.is_valid(db, "device_type", None)
    term_id = meta.get("/api/vocab/device_type").json()[0]["id"]
    meta.delete(f"/api/vocab/items/{term_id}")
    db.expire_all()
    assert not service.is_valid(db, "device_type", "反应釜")
    assert "反应釜" not in service.values(db, "device_type")
    assert "反应釜" in service.values(db, "device_type", active_only=False)


# ── 接到组织那块、工具那块 ───────────────────────────────

@pytest.fixture()
def wired():
    from app.modules.org import hooks
    from app.modules.vocab import router
    from app.tools import outbound

    hooks.clear()
    saved = list(outbound._sensitive_providers)
    outbound.clear_sensitive_terms()
    router.wire()
    yield
    hooks.clear()
    outbound.clear_sensitive_terms()
    for fn in saved:
        outbound.register_sensitive_terms(fn)


def test_customer_directory_is_registered_with_org(wired, db, meta, make_user):
    from app.modules.org import service as org_service
    from app.modules.vocab import service
    from app.modules.vocab.models import VocabTerm

    me = me_of(db, meta.user)
    assert org_service.customer_names(db, me) == []
    service.add_customer(db, me, " 东海大学 ")
    service.add_customer(db, me, "东海大学")          # 再加一次不重复
    service.add_customer(db, me, "青山化工有限公司")
    db.commit()
    assert org_service.customer_names(db, me) == ["东海大学", "青山化工有限公司"]
    term = db.query(VocabTerm).filter_by(vocab_key="customer_name", value="东海大学").one()
    term.is_active = False
    db.commit()
    assert org_service.customer_names(db, me) == ["青山化工有限公司"]
    service.add_customer(db, me, "东海大学")          # 停用过的直接启用
    db.commit()
    assert sorted(org_service.customer_names(db, me)) == ["东海大学", "青山化工有限公司"]
    assert db.query(VocabTerm).filter_by(vocab_key="customer_name").count() == 2


def test_rename_follows_the_requesters_documents(wired, db, meta, make_user):
    from app.modules.documents.models import DocMetadata, Document, KnowledgeBase
    from app.modules.org import hooks

    kb = db.query(KnowledgeBase).first()
    asker, other = make_user("asker"), make_user("other")
    ids = []
    for owner in (asker, other):
        d = Document(kb_id=kb.id, file_name="a.pdf", title="a", file_key="k", uploaded_by_id=owner.id)
        db.add(d)
        db.flush()
        db.add(DocMetadata(document_id=d.id, customer_name="东海大", year=2026, device_type="反应釜", doc_category="方案"))
        ids.append(d.id)
    db.commit()
    hooks.customer_dir("rename")(db, me_of(db, meta.user), "东海大", "东海大学", asker.id)
    db.commit()
    db.expire_all()
    assert db.get(DocMetadata, ids[0]).customer_name == "东海大学"
    assert db.get(DocMetadata, ids[1]).customer_name == "东海大"      # 别人交的不动


def test_customer_names_are_hidden_from_outbound_searches(wired, db, meta):
    from app.tools import outbound

    term_id = meta.post("/api/vocab/customer_name", json={"value": "东海大学"}).json()["id"]
    meta.post("/api/vocab/customer_name", json={"value": "青山化工有限公司"})
    meta.delete(f"/api/vocab/items/{term_id}")          # 停用的也要隐去
    me = me_of(db, meta.user)
    names, _ = outbound.sensitive_terms(db, me)
    assert {"东海大学", "青山化工有限公司"} <= set(names)
    text, changed = outbound.redact_for(db, me, "东海大学 和 青山化工有限公司 的加氢釜")
    assert changed and "东海大学" not in text and "青山化工" not in text


def test_customer_aliases_are_hidden_too(wired, db, meta):
    """客户的简称（别名那一栏）出外网前也隐去，停用的客户也算；一个字的简称太短，不拿来隐。"""
    from app.modules.vocab import service
    from app.tools import outbound

    term_id = meta.post("/api/vocab/customer_name", json={"value": "东海大学", "aliases": "东大、ECU；东"}).json()["id"]
    meta.post("/api/vocab/customer_name", json={"value": "青山化工有限公司", "aliases": "青山化工"})
    meta.delete(f"/api/vocab/items/{term_id}")
    me = me_of(db, meta.user)
    names, nos = service.sensitive_terms(db, me)
    assert names[:2] == ["东海大学", "青山化工有限公司"] and set(names[2:]) == {"东大", "ECU", "东", "青山化工"} and nos == []
    text, changed = outbound.redact_for(db, me, "东大 要的加氢釜，ECU 和 青山化工 都问过，往东走")
    assert changed and "东大" not in text and "ECU" not in text and "青山化工" not in text
    assert "往东走" in text                                   # 一个字的简称没有把不相干的字盖掉


def test_approved_customer_requests_are_backfilled_by_seed(app, db, make_user):
    from app.core.db import new_id, utcnow
    from app.modules.org.models import CustomerRequest
    from app.modules.vocab import seed, service

    u = make_user("req")
    db.add_all([
        CustomerRequest(id=new_id(), company_id=u.company_id, name="东海大", final_name="东海大学", requested_by_id=u.id,
                        requested_at=utcnow(), status="Approved"),
        CustomerRequest(id=new_id(), company_id=u.company_id, name="还没批的", requested_by_id=u.id, requested_at=utcnow(),
                        status="Pending"),
    ])
    db.commit()
    seed.seed(db)
    assert service.customer_names(db) == ["东海大学"]


def test_requests_approved_before_vocab_was_wired_still_count(wired, db, meta, make_user):
    """词表接上之前批的新增客户申请：没补进词表也照样在名单里、照样隐去；词表里停用了的不会又冒出来。"""
    from app.core.db import new_id, utcnow
    from app.modules.org import service as org_service
    from app.modules.org.models import CustomerRequest
    from app.modules.vocab import service
    from app.tools import outbound

    u = make_user("req2")
    for name in ("上海华谊化工", "停用的客户"):
        db.add(CustomerRequest(id=new_id(), company_id=u.company_id, name=name, final_name=name, requested_by_id=u.id,
                               requested_at=utcnow(), status="Approved"))
    db.commit()
    off = meta.post("/api/vocab/customer_name", json={"value": "停用的客户"}).json()["id"]
    meta.delete(f"/api/vocab/items/{off}")
    me = me_of(db, meta.user)
    assert org_service.customer_names(db, me) == ["上海华谊化工"]
    assert service.match_customer(db, "停用的客户") == {"exact": False, "similar": []}
    assert {"上海华谊化工", "停用的客户"} <= set(outbound.sensitive_terms(db, me)[0])
