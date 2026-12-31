"""对话这块第二批补上的：插件开关、每一问之前备工作文件夹（技能、规矩）、附件和记忆进提示、删对话清编号表。"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.core.config import settings
from app.modules.chat import service
from tests.chat.conftest import ask


@pytest.fixture(autouse=True)
def files_root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "files_root", str(tmp_path / "files"))


def context_of(fake_goose, n: int = 0) -> str:
    blocks = fake_goose.acp.prompts[n][1]
    return blocks[0]["text"] if len(blocks) == 2 else ""


def test_plugins_lists_only_switches_this_person_can_use(chat, chat_as, set_config):
    rows = chat.get("/api/chat/plugins").json()
    assert rows[0] == {"code": "web", "label": "联网搜索", "summary": "公司资料里没有、或问的是外面的公开信息时上网查，读网页"}
    assert {r["code"] for r in rows} <= {"web", "browser", "dingtalk", "erp"}          # 只摆替员工去外面办事的那几样
    assert all(set(r) == {"code", "label", "summary"} for r in rows)
    set_config("assistant.tool.web_search", "off")
    assert "web" not in [r["code"] for r in chat.get("/api/chat/plugins").json()]
    set_config("assistant.tool.web_search", "on")
    assert chat_as(permissions=["qa.public"], kind="Customer").get("/api/chat/plugins").json() == []     # 客户不给联网
    assert service.off_tools(["web", "browser", "不认识"]) == {
        "web_search", "open_webpage", "browser_open", "browser_read", "browser_act", "browser_look"}
    assert service.off_tools(None) == set()


def test_every_turn_writes_this_persons_skills_and_rules_into_the_session_folder(chat_as, fake_goose):
    c = chat_as(role="presales")
    events = ask(c, "你好")
    sid = events[0][1]["sessionId"]
    cwd = Path(fake_goose.acp.new_sessions[0]["cwd"])
    assert cwd.name == sid
    skills = cwd / ".agents" / "skills"
    assert (skills / "quotation" / "SKILL.md").is_file() and (skills / "web-search" / "SKILL.md").is_file()
    assert "企业智能助手" in (cwd / ".goosehints").read_text(encoding="utf-8")
    # 自己在技能库里卸载了：下一问之前就没有了
    c.delete("/api/skill-store/quotation/install")
    ask(c, "再问一句", sid)
    assert not (skills / "quotation").exists() and (skills / "datasheet").exists()


def _in_containers(fake_goose, tmp_path, monkeypatch):
    """让假的 goose 像是每人一个容器：实例换成真的 ContainerInstance，容器是假的（落在临时文件夹上）。"""
    from app.goose.docker_runner import ContainerInstance
    from tests.goose.fake_container import FakeContainer

    containers: dict[str, FakeContainer] = {}

    async def ensure(user_id):
        key = str(user_id)
        if key not in fake_goose.instances:
            inst = ContainerInstance(user_key=key, ws_url="ws://fake", http_url="http://fake",
                                     root_dir=Path("/work/.goose"), work_dir=Path("/work/sessions"))
            inst.container = containers[key] = FakeContainer(tmp_path / "containers" / key)
            acp = fake_goose.acp

            async def get_acp():
                return acp
            inst.acp = get_acp
            fake_goose.instances[key] = inst
        return fake_goose.instances[key]

    monkeypatch.setattr(fake_goose, "ensure", ensure)
    return containers


def test_goose_in_a_container_gets_skills_and_rules_inside_the_container(chat_as, fake_goose, tmp_path, monkeypatch):
    containers = _in_containers(fake_goose, tmp_path, monkeypatch)
    c = chat_as(role="presales")
    events = ask(c, "你好")
    sid = events[0][1]["sessionId"]
    assert fake_goose.acp.new_sessions[0]["cwd"] == f"/work/sessions/{sid}"       # goose 拿到的是容器里的路径
    (box,) = containers.values()
    inside = box.host(f"/work/sessions/{sid}")
    assert "企业智能助手" in (inside / ".goosehints").read_text(encoding="utf-8")
    skills = inside / ".agents" / "skills"
    assert (skills / "quotation" / "SKILL.md").is_file() and "不要加载" in (skills / "web-search" / "SKILL.md").read_text("utf-8")
    assert not Path(f"/work/sessions/{sid}").exists()                              # 没有写到后端自己的磁盘上
    assert [n for n, _ in events if n == "error"] == []
    # 自己卸载了：下一问之前容器里的那份也删掉
    c.delete("/api/skill-store/quotation/install")
    ask(c, "再问一句", sid)
    assert not (skills / "quotation").exists() and (skills / "datasheet").exists()


def test_turn_is_refused_when_rules_cannot_be_put_into_the_workdir(chat_as, fake_goose, tmp_path, monkeypatch):
    containers = _in_containers(fake_goose, tmp_path, monkeypatch)
    c = chat_as(role="presales")
    sid = ask(c, "你好")[0][1]["sessionId"]
    next(iter(containers.values())).broken = "volume is read-only"
    asked = len(fake_goose.acp.prompts)
    events = ask(c, "再问一句", sid)
    errors = [d for n, d in events if n == "error"]
    assert errors and "规矩和技能没有备好" in errors[0]["message"]
    assert len(fake_goose.acp.prompts) == asked                                   # 没带规矩的这一问没有交给 goose


def test_turn_is_refused_when_the_rules_file_is_missing(chat_as, fake_goose, tmp_path, monkeypatch):
    from app.goose.settings import goose_settings

    c = chat_as(role="presales")
    monkeypatch.setattr(type(goose_settings), "skills_path", property(lambda self: tmp_path / "nowhere"))
    events = ask(c, "你好")
    assert [d for n, d in events if n == "error"] and fake_goose.acp.prompts == []


def test_customers_get_no_internal_skills(chat_as, fake_goose):
    c = chat_as(role="customer", permissions=["qa.public"])
    ask(c, "你好")
    skills = Path(fake_goose.acp.new_sessions[0]["cwd"]) / ".agents" / "skills"
    assert sorted(d.name for d in skills.iterdir()) == ["goose-doc-guide", "web-search"]


def test_attachments_are_bound_and_told_to_the_model(chat, fake_goose, monkeypatch):
    from app.modules.attachments import router as attachments_router

    monkeypatch.setattr(attachments_router, "_has_read_tool", lambda: False)      # 没有读附件的工具时：文字直接附上
    a = chat.post("/api/chat/attachments", files={"file": ("说明.txt", "设计压力 10 MPa".encode(), "text/plain")}).json()
    assert a["status"] == "Parsed"
    events = ask(chat, "看看这份说明", attachmentIds=[a["id"]])
    sid = events[0][1]["sessionId"]
    ctx = context_of(fake_goose)
    assert "这一问新带了 1 个" in ctx and "《说明.txt》" in ctx and "设计压力 10 MPa" in ctx
    assert chat.get(f"/api/chat/attachments?sessionId={sid}").json()[0]["qaSessionId"] == sid
    assert chat.delete(f"/api/chat/attachments/{a['id']}").json()["code"] == "ATTACH_BOUND"
    ask(chat, "再问一句", sid)
    assert "上传过这些文件" in context_of(fake_goose, 1) and "《说明.txt》" in context_of(fake_goose, 1)


def test_memories_and_project_notes_ride_along(chat, fake_goose):
    chat.post("/api/profile/memories", json={"text": "报价一律按含税价写"})
    pid = chat.post("/api/chat-projects", json={"name": "加氢中试", "description": "客户要 50L 釜"}).json()["id"]
    ask(chat, "你好", projectId=pid)
    ctx = context_of(fake_goose)
    assert "- M1 [偏好] 报价一律按含税价写" in ctx and "这个对话属于项目「加氢中试」" in ctx
    assert chat.get("/api/qa-sessions").json()[0]["projectId"] == pid
    assert chat.get(f"/api/chat-projects/{pid}").json()["sessions"][0]["messages"] == 1
    # 关了记忆：不带了
    chat.put("/api/profile/memories/enabled", json={"enabled": False})
    ask(chat, "再问一句")
    assert context_of(fake_goose, 1) == ""
    # 别人的项目：新对话不归进去
    ask(chat, "第三问", projectId=str(uuid.uuid4()))
    assert chat.get("/api/qa-sessions").json()[0]["projectId"] is None


def test_agent_code_alone_names_its_skill(chat_as, fake_goose):
    c = chat_as(role="presales")
    ask(c, "苯酚加氢一般什么条件", agent="research")
    assert "name 填 literature-review" in context_of(fake_goose)


def test_deleting_a_conversation_drops_the_tools_numbering(chat, fake_goose, db):
    from app.tools import registry

    sid = ask(chat, "你好")[0][1]["sessionId"]
    key = registry.conversation_key(chat.user.id, sid)
    registry.registry.get(key)
    assert registry.registry.peek(key) is not None
    assert chat.post("/api/qa-sessions/hide", json={"ids": [sid]}).json() == {"hidden": 1}
    assert registry.registry.peek(key) is None
    assert chat.post("/api/qa-sessions/hide", json={"ids": [sid]}).json() == {"hidden": 0}
