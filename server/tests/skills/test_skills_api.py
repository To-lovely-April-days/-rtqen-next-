"""技能：系统自带的进库、后台管理、技能库、聊天页的清单、写进对话的工作文件夹。"""
from __future__ import annotations

import io
import json
import zipfile

import pytest
from sqlalchemy import select

from app.core.identity import issue_tool_token, user_from_tool_token
from app.modules.accounts.models import AppUser
from app.modules.chat.models import QaMessage, QaSession
from app.modules.skills import router as skills_router
from app.modules.skills import service
from app.modules.skills.models import AssistantSkill, AssistantSkillVersion, SkillUse


@pytest.fixture()
def manager(auth_client):
    return auth_client(permissions=["template.manage", "qa.internal"])


@pytest.fixture()
def staff(auth_client):
    return auth_client(role="presales")


def cur_of(db, user):
    return user_from_tool_token(db, "Bearer " + issue_tool_token(user.id, ""))


def new_skill(client, code="hx-clean", **over) -> str:
    body = {"code": code, "name": "换热器清洗", "category": "售后与运维", "description": "客户问换热器怎么清洗时用。",
            "body": "# 换热器清洗\n\n先用 steward__search_knowledge 查手册。", "roles": [], **over}
    r = client.post("/api/skills", json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


# ── 系统自带的 ─────────────────────────────────────────────

def test_bundled_skills_are_seeded_at_startup(app, db):
    rows = db.scalars(select(AssistantSkill)).all()
    assert len(rows) == 43
    q = next(s for s in rows if s.code == "quotation")
    assert (q.name, q.category, q.status, q.source, q.in_menu, q.version) == (
        "报价答复与成本估算", "售前与客户", "Enabled", "own", True, 1)
    assert q.updated_by_id is None and "steward__search_prices" in q.body
    assert next(s for s in rows if s.code == "company-profile").in_menu is False
    v = db.scalars(select(AssistantSkillVersion).where(AssistantSkillVersion.skill_id == q.id)).all()
    assert [(x.version, x.note) for x in v] == [(1, "系统自带")]


def test_reseeding_updates_untouched_skills_and_leaves_edited_ones(app, db, tmp_path):
    for code, desc in (("quotation", "新的说明"), ("datasheet", "新的数据表说明"), ("brand-new", "新加的技能")):
        d = tmp_path / code
        d.mkdir()
        (d / "SKILL.md").write_text(f'---\nname: {code}\ndescription: "{desc}"\nmetadata:\n  title: "标题{code}"\n'
                                    f'  category: "其他"\n  status: enabled\n---\n\n# 正文 {code}\n', encoding="utf-8")
    (tmp_path / "_system").mkdir()
    edited = db.scalar(select(AssistantSkill).where(AssistantSkill.code == "datasheet"))
    edited.updated_by_id = db.scalar(select(AppUser.id))             # 有人在后台改过
    db.commit()
    assert service.ensure_bundled(db, tmp_path) == 2
    db.commit()
    db.expire_all()
    q = db.scalar(select(AssistantSkill).where(AssistantSkill.code == "quotation"))
    assert (q.description, q.version, q.name) == ("新的说明", 2, "标题quotation")
    notes = [v.note for v in db.scalars(select(AssistantSkillVersion).where(AssistantSkillVersion.skill_id == q.id))]
    assert notes == ["系统自带", "系统更新自带的技能"]
    assert db.scalar(select(AssistantSkill).where(AssistantSkill.code == "datasheet")).description != "新的数据表说明"
    assert db.scalar(select(AssistantSkill).where(AssistantSkill.code == "brand-new")).status == "Enabled"
    assert service.ensure_bundled(db, tmp_path) == 0                  # 再跑一遍什么都不动


# ── 后台「技能管理」────────────────────────────────────────

def test_admin_endpoints_need_the_permission(staff, audit_rows):
    for r in (staff.get("/api/skills"), staff.get("/api/skills/meta"), staff.post("/api/skills", json={})):
        assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    assert audit_rows("authz.denied")


def test_meta_and_list(manager):
    meta = manager.get("/api/skills/meta").json()
    assert meta["categories"][0] == "公司与产品" and meta["maxBody"] == 6000 and "mit" in meta["licenses"]
    codes = {t["code"]: t["label"] for t in meta["tools"]}
    assert codes["load_skill"] == "加载技能" and "steward__search_knowledge" in codes
    lst = manager.get("/api/skills").json()
    assert lst["answersWeek"] == 0 and lst["answersWithSkillWeek"] == 0 and len(lst["items"]) == 43
    row = next(i for i in lst["items"] if i["code"] == "quotation")
    assert set(row) == {"id", "code", "name", "category", "description", "source", "status", "version", "updatedAt",
                        "roles", "inMenu", "usedWeek", "notHelpfulWeek"}
    assert row["status"] == "Enabled" and row["roles"] == []


def test_create_edit_review_enable_restore_delete(manager, db, audit_rows):
    assert manager.post("/api/skills", json={"code": "选材", "name": "x", "description": "y"}).json()["code"] == "SKILL_CODE"
    assert manager.post("/api/skills", json={"code": "quotation", "name": "x", "description": "y"}).json()["code"] == "SKILL_DUP"
    assert manager.post("/api/skills", json={"code": "web-search", "name": "x", "description": "y"}).json()["code"] == "SKILL_CODE"
    assert manager.post("/api/skills", json={"code": "a-b", "name": " ", "description": "y"}).json()["code"] == "SKILL_NAME"
    assert manager.post("/api/skills", json={"code": "a-b", "name": "x", "description": ""}).json()["code"] == "SKILL_DESC"

    sid = new_skill(manager, "HX Clean!!", roles=["presales", " presales ", ""])
    d = manager.get(f"/api/skills/{sid}").json()
    assert (d["code"], d["status"], d["version"], d["roles"], d["category"]) == ("hx-clean", "Draft", 1, ["presales"], "售后与运维")
    assert d["unknownTools"] == [] and d["length"] > 10 and d["reviewer"] is None and d["refDocs"] == []
    assert [(v["version"], v["note"], v["editor"]) for v in d["versions"]] == [(1, "新建", manager.user.display_name)]

    # 只改角色不算改内容：版本不动
    body = {"name": d["name"], "category": d["category"], "description": d["description"], "body": d["body"], "roles": []}
    assert manager.put(f"/api/skills/{sid}", json=body).json() == {"version": 1, "status": "Draft"}
    assert manager.put(f"/api/skills/{sid}", json={**body, "submit": True}).json() == {"version": 1, "status": "Review"}
    assert manager.post(f"/api/skills/{sid}/status", json={"status": "enabled"}).status_code == 204
    d = manager.get(f"/api/skills/{sid}").json()
    assert d["status"] == "Enabled" and d["reviewer"] == manager.user.display_name and d["reviewedAt"]

    # 改了内容：留一版，要重新审核才给助手用
    r = manager.put(f"/api/skills/{sid}", json={**body, "body": "# 换热器清洗\n\n先用 web_fetch 看 [待写]", "note": "补一步"})
    assert r.json() == {"version": 2, "status": "Draft"}
    d = manager.get(f"/api/skills/{sid}").json()
    assert d["unknownTools"] == ["web_fetch"] and d["versions"][0]["note"] == "补一步"
    assert manager.post(f"/api/skills/{sid}/status", json={"status": "enabled"}).json() == {
        "code": "SKILL_EMPTY", "message": "正文还有「待写」的地方，写完再启用"}
    long = {**body, "body": "字" * 6001}
    manager.put(f"/api/skills/{sid}", json=long)
    assert manager.post(f"/api/skills/{sid}/status", json={"status": "enabled"}).json()["code"] == "SKILL_LONG"
    assert manager.put(f"/api/skills/{sid}", json={**body, "body": "字" * 20001}).json()["code"] == "SKILL_TOO_LONG"

    assert manager.get(f"/api/skills/{sid}/versions/1").json()["body"].startswith("# 换热器清洗")
    assert manager.get(f"/api/skills/{sid}/versions/9").status_code == 404
    assert manager.post(f"/api/skills/{sid}/restore/1").json() == {"version": 4}
    d = manager.get(f"/api/skills/{sid}").json()
    assert d["status"] == "Review" and "steward__search_knowledge" in d["body"] and d["versions"][0]["note"] == "退回到 v1"

    assert manager.post(f"/api/skills/{sid}/menu", json={"inMenu": False}).status_code == 204
    assert manager.get(f"/api/skills/{sid}").json()["inMenu"] is False

    exp = manager.get(f"/api/skills/{sid}/export")
    assert exp.headers["content-disposition"] == 'attachment; filename="hx-clean-SKILL.md"'
    assert exp.text.startswith("---\nname: hx-clean\ndescription: 客户问换热器怎么清洗时用。\n---\n\n# 换热器清洗\n\n先用")

    assert manager.delete(f"/api/skills/{sid}").status_code == 204
    assert manager.get(f"/api/skills/{sid}").status_code == 404
    for action in ("skill.create", "skill.update", "skill.status", "skill.restore", "skill.menu", "skill.delete"):
        assert audit_rows(action), action


def test_import_checks_first_then_saves_a_draft(manager):
    md = ("---\nname: Reaction Balancing\ndescription: Balance chemical equations.\nlicense: Apache-2.0\n---\n\n"
          "# Body\nUse web_fetch and `bash` to run.\n").encode()
    r = manager.post("/api/skills/import", files={"file": ("SKILL.md", md, "text/markdown")}, data={"dryRun": "true"})
    assert r.status_code == 200, r.text
    c = r.json()["checks"]
    assert r.json()["saved"] is None and c["code"] == "reaction-balancing" and c["licenseOk"] is True
    assert c["unknownTools"] == ["web_fetch", "bash"] and c["exists"] is False and c["maxBody"] == 6000

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("skill/SKILL.md", md)
        z.writestr("skill/scripts/run.py", "print(1)")
        z.writestr("skill/references/data.md", "# 数据")
    r = manager.post("/api/skills/import", files={"file": ("skill.zip", buf.getvalue(), "application/zip")},
                     data={"dryRun": "false", "translate": "true", "category": "安全与化学"})
    assert r.status_code == 200, r.text
    assert r.json()["checks"]["scripts"] == ["skill/scripts/run.py"] and r.json()["checks"]["references"] == ["skill/references/data.md"]
    d = manager.get(f"/api/skills/{r.json()['saved']}").json()
    assert (d["status"], d["source"], d["license"], d["category"]) == ("Draft", "adapted", "Apache-2.0", "安全与化学")
    assert "没有翻译" in d["versions"][0]["note"]                    # 让模型先译成中文那一步没接，照实写

    again = manager.post("/api/skills/import", files={"file": ("SKILL.md", md, "text/markdown")}, data={"dryRun": "false"})
    assert again.json()["code"] == "SKILL_DUP"
    no_license = b"---\nname: x-y\ndescription: d\n---\nbody"
    assert manager.post("/api/skills/import", files={"file": ("SKILL.md", no_license, "text/markdown")},
                        data={"dryRun": "false"}).json()["code"] == "SKILL_LICENSE"
    assert manager.post("/api/skills/import", files={"file": ("a.zip", b"not zip", "application/zip")}).json()["code"] == "SKILL_FILE"


# ── 谁能用哪些 ───────────────────────────────────────────

def test_chat_menu_follows_role_status_menu_and_my_uninstalls(manager, staff, auth_client, db):
    sid = new_skill(manager, roles=["aftersales"], submit=True)
    manager.post(f"/api/skills/{sid}/status", json={"status": "enabled"})
    mine = staff.get("/api/chat/skills").json()
    codes = [s["code"] for s in mine]
    assert "quotation" in codes and "hx-clean" not in codes            # 只给售后的，售前看不到
    assert "company-profile" not in codes                              # 不进清单的
    assert set(mine[0]) == {"code", "name", "category", "description", "ppt"}
    assert next(s for s in mine if s["code"] == "ppt-files")["ppt"] is True
    assert "hx-clean" in [s["code"] for s in auth_client(role="aftersales").get("/api/chat/skills").json()]
    # 没有内部问答权限的（客户）：没点名给他角色的技能都不给
    assert auth_client(role="customer", permissions=["qa.public"]).get("/api/chat/skills").json() == []

    assert staff.delete("/api/skill-store/quotation/install").json() == {"code": "quotation", "installed": False}
    assert "quotation" not in [s["code"] for s in staff.get("/api/chat/skills").json()]
    db.expire_all()
    assert json.loads(db.get(AppUser, staff.user.id).skills_off) == ["quotation"]
    assert staff.put("/api/skill-store/quotation/install").json() == {"code": "quotation", "installed": True}
    assert "quotation" in [s["code"] for s in staff.get("/api/chat/skills").json()]

    # 停用的不给
    q = db.scalar(select(AssistantSkill).where(AssistantSkill.code == "quotation"))
    manager.post(f"/api/skills/{q.id}/status", json={"status": "draft"})
    assert "quotation" not in [s["code"] for s in staff.get("/api/chat/skills").json()]


def test_skill_store_cards_and_detail(staff):
    store = staff.get("/api/skill-store").json()
    assert store["categories"] == ["工艺与过程", "反应与合成", "设备与装备", "安全与控制", "生产与运营", "工程设计", "通用工具"]
    codes = [s["code"] for s in store["skills"]]
    assert codes[:3] == ["research-to-selection", "tech-agreement", "quotation"]      # 设计稿上的顺序
    assert "company-profile" not in codes and "product-catalog" not in codes          # 公司介绍这类不摆出来
    q = next(s for s in store["skills"] if s["code"] == "quotation")
    assert q["category"] == "生产与运营" and q["blurb"].startswith("给客户正式报价函") and q["icon"] == "quotation"
    assert q["installed"] is True and q["usable"] is True
    p = next(s for s in store["skills"] if s["code"] == "physical-properties")
    assert p["icon"] == "literature-review" and p["blurb"]                              # 没写卡片话的用技能自己的说明
    d = staff.get("/api/skill-store/research-to-selection").json()
    assert d["exampleOut"].startswith("采用常压规整填料精馏塔") and d["detail"].startswith("研读客户工艺")
    assert set(d) == {"code", "name", "category", "icon", "detail", "exampleIn", "exampleOut", "installed", "usable"}
    for r in (staff.get("/api/skill-store/company-profile"), staff.put("/api/skill-store/nope/install")):
        assert r.status_code == 404 and r.json() == {"code": "NOT_FOUND", "message": "没有这个技能"}


# ── 写进对话的工作文件夹 ─────────────────────────────────────

def test_workdir_gets_only_the_skills_this_person_may_use(manager, staff, auth_client, db, tmp_path, set_config):
    sid = new_skill(manager, roles=["aftersales"], submit=True)
    manager.post(f"/api/skills/{sid}/status", json={"status": "enabled"})
    staff.delete("/api/skill-store/quotation/install")
    set_config("assistant.company_profile", "做高压反应釜的。")
    set_config("assistant.company_rules", "- 报价先问销售负责人\n不承诺交期")
    cwd = tmp_path / "work"
    cwd.mkdir()
    me = cur_of(db, staff.user)
    service.prepare_workdir(db, me, None, {}, cwd)
    root = cwd / ".agents" / "skills"
    have = {d.name for d in root.iterdir()}
    assert "datasheet" in have and "company-profile" in have           # 不进清单的照样给助手用
    assert "quotation" not in have and "hx-clean" not in have          # 卸载了的、别的角色的不给
    assert {"goose-doc-guide", "web-search"} <= have                    # 盖掉 goose 自带的两个
    text = (root / "datasheet" / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: datasheet\ndescription: \"") and "\n---\n\n# " in text
    assert "不要加载" in (root / "web-search" / "SKILL.md").read_text(encoding="utf-8")

    hints = (cwd / ".goosehints").read_text(encoding="utf-8")
    assert "{{" not in hints and "<!--" not in hints
    assert "你是上海霍桐实验仪器有限公司自己开发的企业智能助手" in hints and "关于公司：做高压反应釜的。" in hints
    assert "公司定的规则（照着做）：\n- 报价先问销售负责人\n- 不承诺交期" in hints
    assert f"提问人：{staff.user.display_name}" in hints

    # 装回来、角色换成售后：下一问之前重写，马上生效；用户自己放的文件夹不动
    (root / "my-own").mkdir()
    staff.put("/api/skill-store/quotation/install")
    after = cur_of(db, auth_client(role="aftersales").user)
    service.prepare_workdir(db, after, None, {}, cwd)
    have = {d.name for d in root.iterdir()}
    assert {"quotation", "hx-clean", "my-own"} <= have
    db.expire_all()
    q = db.scalar(select(AssistantSkill).where(AssistantSkill.code == "datasheet"))
    q.status = "Draft"
    db.commit()
    service.prepare_workdir(db, after, None, {}, cwd)
    assert not (root / "datasheet").exists() and (root / "my-own").exists()


def test_named_skill_agent_and_admin_try_out(manager, staff, db, tmp_path):
    me = cur_of(db, staff.user)
    assert service.prompt_context(db, me, None, {"skill": "quotation"}) == \
        "这一问用户点名要用技能「报价答复与成本估算」：先用 load_skill 加载它（name 填 quotation），再按它的要求回答。"
    assert "literature-review" in service.prompt_context(db, me, None, {"agent": "research"})      # 从智能体开的对话
    assert service.prompt_context(db, me, None, {}) is None
    assert service.prompt_context(db, me, None, {"skill": "nope"}) is None
    staff.delete("/api/skill-store/quotation/install")
    assert service.prompt_context(db, me, None, {"skill": "quotation"}) is None                   # 自己卸载了的不提

    # 后台试技能：草稿也能试；关着的那一边不放这个技能
    sid = new_skill(manager, "draft-skill")
    admin = cur_of(db, manager.user)
    on = {"skillTest": {"code": "draft-skill", "on": True}}
    assert "draft-skill" in service.prompt_context(db, admin, None, on)
    cwd = tmp_path / "w"
    cwd.mkdir()
    service.prepare_workdir(db, admin, None, on, cwd)
    assert (cwd / ".agents" / "skills" / "draft-skill" / "SKILL.md").is_file()
    off = {"skillTest": {"code": "quotation", "on": False}}
    service.prepare_workdir(db, admin, None, off, cwd)
    assert not (cwd / ".agents" / "skills" / "quotation").exists() and not (cwd / ".agents" / "skills" / "draft-skill").exists()
    assert service.prompt_context(db, admin, None, off) is None
    # 没有管理权限的人带这个参数不管用
    service.prepare_workdir(db, cur_of(db, staff.user), None, on, cwd)
    assert not (cwd / ".agents" / "skills" / "draft-skill").exists()
    assert sid


def test_loaded_skills_are_counted_per_answer(manager, staff, db):
    me = cur_of(db, staff.user)
    s = QaSession(user_id=staff.user.id, company_id=staff.user.company_id, title="报价")
    db.add(s)
    db.flush()
    m = QaMessage(session_id=s.id, question="报个价", answer="好", intent="assistant", payload={"kind": "assistant", "steps": [
        {"id": "t0", "tool": "think", "status": "done"},
        {"id": "c1", "tool": "load_skill", "label": "加载技能", "detail": "quotation", "status": "done"},
        {"id": "c2", "tool": "load_skill", "label": "加载技能", "detail": "quotation/refs.md", "status": "done"},
        {"id": "c3", "tool": "load_skill", "label": "加载技能", "detail": "datasheet", "status": "error"},
        {"id": "c4", "tool": "search_knowledge", "detail": "pfd-pid", "status": "done"}]})
    db.add(m)
    db.flush()
    assert service.loaded_codes(m.payload) == ["quotation"]
    service.on_answer(db, me, m, None)
    service.on_answer(db, me, m, None)                                  # 存两次进度也只记一次
    m.helpful = False
    db.commit()
    uses = db.scalars(select(SkillUse)).all()
    assert len(uses) == 1 and uses[0].version == 1 and uses[0].user_id == staff.user.id
    lst = manager.get("/api/skills").json()
    assert lst["answersWeek"] == 1 and lst["answersWithSkillWeek"] == 1
    row = next(i for i in lst["items"] if i["code"] == "quotation")
    assert (row["usedWeek"], row["notHelpfulWeek"]) == (1, 1)
    d = manager.get(f"/api/skills/{row['id']}").json()
    assert (d["usedWeek"], d["notHelpfulWeek"]) == (1, 1)


def test_wire_registers_hooks_once():
    from app.modules.chat import service as chat

    before = (list(chat._workdir_preps), list(chat._prompt_context), list(chat._answer_listeners))
    try:
        skills_router.wire()
        skills_router.wire()
        assert chat._workdir_preps.count(service.prepare_workdir) == 1
        assert chat._prompt_context.count(service.prompt_context) == 1
        assert chat._answer_listeners.count(service.on_answer) == 1
    finally:
        chat._workdir_preps[:], chat._prompt_context[:], chat._answer_listeners[:] = before


def test_rules_name_the_model_really_in_use(app, db, make_user, set_config, monkeypatch):
    """系统设置里没填过模型名：规矩里写环境变量里的那个；填过的写填的。"""
    from app.core.deps import build_current_user
    from app.goose.settings import goose_settings
    from app.modules.skills.service import rules_text

    monkeypatch.setattr(goose_settings, "goose_model", "company-model-32b")
    me = build_current_user(db, make_user().id, check_session=False)
    assert "（company-model-32b）" in rules_text(db, me)
    set_config("model.chat.name", "other-model")
    db.expire_all()
    text = rules_text(db, me)
    assert "（other-model）" in text and "company-model-32b" not in text
