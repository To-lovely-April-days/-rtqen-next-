"""长期记忆：写入前的检查（照老系统 MemoryAndLiteratureTests 的记忆部分）和「我的记忆」接口。"""
from __future__ import annotations

import pytest

from app.core.errors import ApiError
from app.core.identity import issue_tool_token, user_from_tool_token
from app.modules.memory import guard, service
from app.modules.memory import router as memory_router


@pytest.mark.parametrize(("text", "why"), [
    ("报价一律按含税价写", None),
    ("负责华东区的加氢项目", None),
    ("设计压力习惯按 1.1 倍操作压力取", None),
    ("张工手机 13812345678", "手机号"),
    ("发给 zhang@example.com", "邮箱"),
    ("身份证 11010119900307123X", "身份证号"),
    ("卡号 6222021234567890123", "银行卡号"),
    ("系统密码：abc123", "口令"),
    ("座机 021-61234567", "电话号码"),
])
def test_memory_guard_keeps_preferences_and_rejects_sensitive(text, why):
    r = guard.reject(text)
    if why is None:
        assert r is None
    else:
        assert why in r


def test_memory_guard_limits_length_and_normalizes_kind():
    assert guard.reject("好") is not None
    assert guard.reject("字" * 201) is not None
    assert guard.reject("字" * 200) is None
    assert guard.normalize_kind(" 客户 ") == "客户"
    assert guard.normalize_kind("随便") == "偏好"
    assert guard.normalize_kind(None) == "偏好"


@pytest.fixture()
def me(auth_client):
    return auth_client(permissions=["qa.internal"])


def test_my_memories_add_edit_delete(me, audit_rows):
    assert me.get("/api/profile/memories").json() == {"globalOn": True, "enabled": True, "max": 50, "items": []}
    r = me.post("/api/profile/memories", json={"text": "  报价一律按含税价写 ", "kind": "偏好"})
    assert r.status_code == 200, r.text
    row = r.json()
    assert row["text"] == "报价一律按含税价写" and row["kind"] == "偏好" and row["source"] == "manual"
    assert set(row) == {"id", "kind", "text", "source", "createdAt", "updatedAt"}
    # 一模一样的不重复记
    assert me.post("/api/profile/memories", json={"text": "报价一律按含税价写"}).json()["id"] == row["id"]
    assert me.post("/api/profile/memories", json={"text": "在跟华东的加氢项目", "kind": "不认识的"}).json()["kind"] == "偏好"

    assert me.put(f"/api/profile/memories/{row['id']}", json={"text": "报价按不含税价写", "kind": "工作"}).status_code == 204
    items = me.get("/api/profile/memories").json()["items"]
    assert [(i["text"], i["kind"]) for i in items] == [("报价按不含税价写", "工作"), ("在跟华东的加氢项目", "偏好")]

    assert me.delete(f"/api/profile/memories/{row['id']}").status_code == 204
    assert me.delete(f"/api/profile/memories/{row['id']}").status_code == 204        # 本来就没有也不报错
    assert len(me.get("/api/profile/memories").json()["items"]) == 1
    # 操作记录只记动作，不记内容
    for action in ("memory.add", "memory.update", "memory.delete"):
        rows = audit_rows(action)
        assert rows and all(r.target_type == "memory" and not r.detail for r in rows)


def test_rejected_full_and_missing(me, set_config):
    r = me.post("/api/profile/memories", json={"text": "张工手机 13812345678"})
    assert r.status_code == 422 and r.json() == {"code": "MEMORY_REJECTED", "message": "含有手机号，这类敏感信息不记"}
    assert me.post("/api/profile/memories", json={"text": "好"}).json()["message"] == "内容太短"
    set_config("assistant.memory_max", "5")
    for i in range(5):
        assert me.post("/api/profile/memories", json={"text": f"第 {i} 条偏好"}).status_code == 200
    assert me.post("/api/profile/memories", json={"text": "第六条"}).json() == {
        "code": "MEMORY_FULL", "message": "记忆已经满了，先删掉几条不用的"}
    r = me.put("/api/profile/memories/00000000-0000-0000-0000-000000000001", json={"text": "改一条没有的"})
    assert r.status_code == 422 and r.json()["code"] == "MEMORY_NOT_FOUND"


def test_other_peoples_memories_do_not_exist(me, auth_client):
    row = me.post("/api/profile/memories", json={"text": "只有我自己看得到"}).json()
    other = auth_client(permissions=["qa.internal"])
    assert other.get("/api/profile/memories").json()["items"] == []
    assert other.put(f"/api/profile/memories/{row['id']}", json={"text": "别人来改"}).json()["code"] == "MEMORY_NOT_FOUND"
    assert other.delete(f"/api/profile/memories/{row['id']}").status_code == 204
    assert len(me.get("/api/profile/memories").json()["items"]) == 1                  # 没被别人删掉


def test_switch_per_person_and_globally(me, db, set_config, audit_rows):
    cur = user_from_tool_token(db, "Bearer " + issue_tool_token(me.user.id, ""))
    me.post("/api/profile/memories", json={"text": "报价一律按含税价写"})
    me.post("/api/profile/memories", json={"text": "在跟上海某客户的 50L 釜", "kind": "客户"})
    assert service.active(db, cur)
    text = service.prompt_context(db, cur, None, {})
    assert text.splitlines()[1:] == ["- M1 [偏好] 报价一律按含税价写", "- M2 [客户] 在跟上海某客户的 50L 釜"]

    assert me.put("/api/profile/memories/enabled", json={"enabled": False}).status_code == 204
    db.expire_all()
    assert me.get("/api/profile/memories").json()["enabled"] is False
    assert not service.active(db, cur) and service.prompt_context(db, cur, None, {}) is None
    with pytest.raises(ApiError) as e:
        service.remember(db, cur, "记一条", "偏好")
    assert e.value.code == "MEMORY_OFF"
    assert audit_rows("memory.disable")

    me.put("/api/profile/memories/enabled", json={"enabled": True})
    set_config("assistant.memory", "off")
    db.expire_all()
    assert me.get("/api/profile/memories").json()["globalOn"] is False and not service.active(db, cur)


def test_remember_and_forget_for_the_tools(me, db):
    cur = user_from_tool_token(db, "Bearer " + issue_tool_token(me.user.id, ""))
    a = service.remember(db, cur, "回答先给结论", "偏好")
    service.remember(db, cur, "负责华东区", "工作")
    assert a["source"] == "chat"
    with pytest.raises(ApiError):
        service.remember(db, cur, "密码是 abc", None)
    assert [no for no, _ in service.numbered(db, cur)] == ["M1", "M2"]
    assert service.forget(db, cur, "M9") is False and service.forget(db, cur, "乱写") is False
    assert service.forget(db, cur, "m1") is True
    assert [m.text for _, m in service.numbered(db, cur)] == ["负责华东区"]
    assert service.forget(db, cur, a["id"]) is False
    assert service.stats(db, cur.company_id) == (1, 1)


def test_wire_registers_the_prompt_hook():
    from app.modules.chat import service as chat

    memory_router.wire()
    memory_router.wire()
    assert chat._prompt_context.count(service.prompt_context) == 1
