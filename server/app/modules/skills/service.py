"""技能的规则：谁能用哪些技能、每条对话开问前把它们写进工作文件夹（goose 从那里找技能）、系统自带的技能进库、使用次数。

goose 怎么找技能（读源码 + 用 1.64.0 实测过）：

- 每条对话的工作文件夹（``session/new`` 的 cwd）下的 ``.agents/skills/<代号>/SKILL.md``；每次提问都重新看一遍，所以改了马上生效。
- 技能清单（代号 + description）进系统提示词；模型要用时调 goose 自带的 ``load_skill``（参数 name = 代号）拿全文。
- goose 自带两个技能（goose-doc-guide、web-search），关不掉；同名的技能放在工作文件夹里会盖过它们，
  所以这里各放一个「本平台不用」的空壳，免得模型去翻 goose 的说明书、或者照它的办法绕开我们的联网搜索。
- 工作文件夹里的 ``.goosehints`` 会进系统提示词：每条对话都要守的规矩（``skills/_system/规矩.md``）就写在那。

所以「每个人只看到自己角色能用的技能」的做法是：每一问之前按这个人当下的角色、卸载名单把该有的写进去、不该有的删掉。

工作文件夹不一定在后端这台机器上（每人一个容器时在容器的卷里），所以读写都走 ``app.goose.workdir``，不自己拼路径。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.goose.settings import goose_settings
from app.goose.workdir import WorkdirError, as_workdir
from app.modules.accounts.models import AppUser, Company
from app.modules.skills import agents, files
from app.modules.skills.models import AssistantSkill, AssistantSkillVersion, SkillUse

log = logging.getLogger("rtqen.skills")

CATEGORIES = ["公司与产品", "售前与客户", "设计与标准", "图纸与文档", "售后与运维", "安全与化学", "其他"]
STATUSES = {"enabled": "Enabled", "review": "Review", "draft": "Draft"}

# goose 自带、关不掉的两个技能：用同名的空壳盖掉
SHADOWED = {
    "goose-doc-guide": "本平台不用这一项，不要加载。",
    "web-search": "本平台不用这一项，不要加载；要上网查用 steward__web_search。",
}
SKILLS_SUBDIR = Path(".agents") / "skills"
HINTS_FILE = ".goosehints"
# 我们写进去的技能文件夹里放这个记号：清理时只删带记号的，别的（万一用户自己放的）不动
MARK = ".rtqen"


# ── 本人卸载的技能（app_user.skills_off：JSON 字符串数组）────────────

def parse_codes(raw: str | None) -> list[str]:
    """坏了的、空的都当没有（老系统 CodeList）。"""
    if not raw or not raw.strip():
        return []
    try:
        v = json.loads(raw)
    except ValueError:
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def write_codes(codes: list[str]) -> str:
    return json.dumps(list(dict.fromkeys(codes)), ensure_ascii=False)


def skills_off(db: Session, me: CurrentUser) -> list[str]:
    return parse_codes(db.scalar(select(AppUser.skills_off).where(AppUser.id == me.id)))


def set_installed(db: Session, me: CurrentUser, code: str, on: bool) -> None:
    u = db.get(AppUser, me.id)
    if u is None:
        return
    off = parse_codes(u.skills_off)
    if on:
        off = [c for c in off if c != code]
    elif code not in off:
        off.append(code)
    u.skills_off = write_codes(off)
    db.commit()


# ── 谁能用哪些 ───────────────────────────────────────────

def role_allows(skill: AssistantSkill, me: CurrentUser) -> bool:
    """给了角色名单的只给名单里的角色；没给的给所有内部员工（有内部问答权限的）。"""
    roles = [str(r).strip().lower() for r in (skill.roles or []) if str(r).strip()]
    if not roles:
        return me.has("qa.internal")
    return (me.role_code or "").lower() in roles


def enabled_for(db: Session, me: CurrentUser) -> list[AssistantSkill]:
    """这个人的角色能用的、已启用的技能（不看他自己卸载了哪些）。"""
    rows = db.scalars(select(AssistantSkill).where(
        AssistantSkill.company_id == me.company_id, AssistantSkill.status == "Enabled")
        .order_by(AssistantSkill.category, AssistantSkill.name)).all()
    return [s for s in rows if role_allows(s, me)]


def visible_for(db: Session, me: CurrentUser) -> list[AssistantSkill]:
    """助手答这个人的问题时能加载的技能：角色能用、已启用、本人没卸载。"""
    off = set(skills_off(db, me))
    return [s for s in enabled_for(db, me) if s.code not in off]


def by_code(db: Session, company_id: uuid.UUID, code: str) -> AssistantSkill | None:
    return db.scalar(select(AssistantSkill).where(AssistantSkill.company_id == company_id, AssistantSkill.code == code))


# ── 写进对话的工作文件夹 ─────────────────────────────────────

def _test_of(body: dict[str, Any] | None) -> tuple[str, bool] | None:
    """后台「试技能」带来的：{code, on}。"""
    t = (body or {}).get("skillTest")
    if isinstance(t, dict) and isinstance(t.get("code"), str) and t["code"].strip():
        return t["code"].strip(), bool(t.get("on"))
    return None


def session_skills(db: Session, me: CurrentUser, body: dict[str, Any] | None = None) -> list[AssistantSkill]:
    """这一问这条对话里放哪些技能。后台试技能时：开着的那一边保证有它（没启用的草稿也放），关着的那一边去掉它。"""
    skills = visible_for(db, me)
    test = _test_of(body)
    if test is not None and me.has("template.manage"):
        code, on = test
        skills = [s for s in skills if s.code != code]
        if on:
            s = by_code(db, me.company_id, code)
            if s is not None:
                skills.insert(0, s)
    return skills


def write_skills(cwd: Any, skills: list[AssistantSkill]) -> list[str]:
    """把技能写进工作文件夹的 ``.agents/skills``：该有的写上，我们以前写的、现在不该有的删掉。返回写进去的代号。

    ``cwd`` 是 ``app.goose.workdir`` 的工作文件夹对象（goose 在容器里跑时文件要送进容器），给本机路径也行。"""
    wd = as_workdir(cwd)
    sub = SKILLS_SUBDIR.as_posix()
    want: dict[str, str] = {code: files.for_goose(code, note, f"# {code}\n\n{note}\n") for code, note in SHADOWED.items()}
    for s in skills:
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", s.code or "") and len(s.code) <= 64 and s.code not in SHADOWED:
            want[s.code] = files.for_goose(s.code, f"{s.name}：{s.description}" if s.name else s.description, s.body)
    wd.remove_dirs(sub, [name for name in wd.marked_dirs(sub, MARK) if name not in want])
    out: dict[str, str] = {}
    for code, text in want.items():
        out[f"{sub}/{code}/SKILL.md"] = text
        out[f"{sub}/{code}/{MARK}"] = ""
    wd.write_files(out)
    return [c for c in want if c not in SHADOWED]


def rules_text(db: Session, me: CurrentUser) -> str:
    """每条对话都要守的规矩：``skills/_system/规矩.md`` 填上公司、提问人、后台配的公司简介和公司规则。文件没有就是空的。"""
    path = goose_settings.skills_path / "_system" / "规矩.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        log.error("找不到规矩文件：%s（助手这一轮没有带上公司的规矩）", path)
        return ""
    text = re.sub(r"<!--.*?-->\s*", "", text, flags=re.S)
    company = db.scalar(select(Company.name).where(Company.id == me.company_id)) or "本公司"
    profile = runtime_config.get_str(db, "assistant.company_profile", "").strip()
    model = (runtime_config.get_str(db, "model.chat.name", "") or goose_settings.goose_model or "").strip()
    if model.endswith("-default"):
        model = ""                                # 部署包占位名不往外说
    rules = [r.strip(" -\t") for r in runtime_config.get_str(db, "assistant.company_rules", "").splitlines()
             if r.strip(" -\t")]
    from app.modules.accounts.models import Role

    who = me.display_name or me.username
    role_name = db.scalar(select(Role.name).where(Role.id == me.role_id))
    if role_name:
        who += f"（{role_name}）"
    fill = {
        "company": company,
        "user": who,
        "model_note": f"（{model}）" if model else "",
        "profile_line": f"关于公司：{profile}" if profile else "",
        "rules_block": ("公司定的规则（照着做）：\n- " + "\n- ".join(rules)) if rules else "",
    }
    for k, v in fill.items():
        text = text.replace("{{" + k + "}}", v)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def prepare_workdir(db: Session, me: CurrentUser, session: Any, body: dict[str, Any], cwd: Any) -> None:  # noqa: ARG001
    """每一问交给 goose 之前（对话那块调）：把这个人现在能用的技能和规矩写进这条对话的工作文件夹。

    ``cwd`` 是对话那块给的工作文件夹对象（本机的或容器里的，见 ``app.goose.workdir``）。
    没写成、或者规矩文件是空的，抛 ``WorkdirError``：没有规矩的助手不许作答（规矩里有进价保密、先查公司资料这些）。"""
    wd = as_workdir(cwd)
    text = rules_text(db, me)
    if not text.strip():
        raise WorkdirError("规矩文件（skills/_system/规矩.md）找不到或是空的。")
    write_skills(wd, session_skills(db, me, body))
    wd.write_files({HINTS_FILE: text})


def prompt_context(db: Session, me: CurrentUser, session: Any, body: dict[str, Any]) -> str | None:
    """这一问点名要用的技能（「＋ → 技能」里选的、从智能体开的对话、后台试技能）：告诉模型先加载它。"""
    test = _test_of(body)
    code = None
    if test is not None and me.has("template.manage"):
        if not test[1]:
            return None
        code = test[0]
    code = code or (body.get("skill") if isinstance(body.get("skill"), str) else None) \
        or agents.skill_of(body.get("agent") if isinstance(body.get("agent"), str) else None)
    if not code or not code.strip():
        return None
    s = next((x for x in session_skills(db, me, body) if x.code == code.strip()), None)
    if s is None:
        return None
    return f"这一问用户点名要用技能「{s.name}」：先用 load_skill 加载它（name 填 {s.code}），再按它的要求回答。"


# ── 系统自带的技能进库 ──────────────────────────────────────

def bundled(root: Path | None = None) -> list[tuple[files.Parsed, str, str, str, str, bool]]:
    """读 ``skills/<代号>/SKILL.md``：返回 [(解析结果, 中文名, 分类, 来源, 状态, 进不进清单)]。下划线开头的文件夹和 tools 不算。"""
    root = root or goose_settings.skills_path
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        f = d / "SKILL.md"
        if not d.is_dir() or d.name.startswith(("_", ".")) or d.name == "tools" or not f.is_file():
            continue
        p = files.parse(f.read_text(encoding="utf-8"))
        if not p.name.strip():
            continue
        status = STATUSES.get((p.meta.get("status") or "").lower(), "Draft")
        out.append((p, p.meta.get("title") or p.name, p.meta.get("category") or "其他", p.meta.get("source") or "own",
                    status, p.meta.get("menu") != "hidden"))
    return out


def ensure_bundled(db: Session, root: Path | None = None) -> int:
    """系统自带的技能（照老系统 Seeder.EnsureSkillsAsync）：
    · 公司还没有这个代号的技能 → 加上；
    · 已有、但从没被人在后台改过（updated_by_id 为空）且内容和这版不同 → 换成这版，留一个版本记录；
    · 有人改过的一律不动。
    返回动了几条（不提交）。"""
    seeds = bundled(root)
    if not seeds:
        return 0
    changed = 0
    for (company_id,) in db.execute(select(Company.id)).all():
        existing = {s.code: s for s in db.scalars(select(AssistantSkill).where(AssistantSkill.company_id == company_id))}
        now = utcnow()
        for p, title, category, source, status, in_menu in seeds:
            skill = existing.get(p.name)
            if skill is None:
                skill = AssistantSkill(id=new_id(), company_id=company_id, code=p.name, name=title, category=category,
                                       description=p.description, body=p.body, source=source, license=p.license,
                                       status=status, version=1, updated_at=now, created_at=now, in_menu=in_menu,
                                       roles=[], ref_doc_ids=[])
                db.add(skill)
                db.add(AssistantSkillVersion(skill_id=skill.id, version=1, name=title, description=p.description,
                                             body=p.body, note="系统自带", edited_at=now))
                changed += 1
                continue
            if skill.updated_by_id is not None:
                continue                                  # 有人改过，不动
            if (skill.body == p.body and skill.description == p.description and skill.name == title
                    and skill.status == status):
                continue
            skill.name, skill.category, skill.description, skill.body = title, category, p.description, p.body
            skill.source, skill.status, skill.updated_at = source, status, now
            skill.version += 1
            db.add(AssistantSkillVersion(skill_id=skill.id, version=skill.version, name=title,
                                         description=p.description, body=p.body, note="系统更新自带的技能", edited_at=now))
            changed += 1
    db.flush()
    return changed


# ── 用了几次 ─────────────────────────────────────────────

LOAD_TOOLS = ("load_skill", "load")


def loaded_codes(payload: Any) -> list[str]:
    """一轮回答里加载过哪些技能：看「查了几步」里加载技能的那几步（说明就是技能的代号）。"""
    out: list[str] = []
    for step in (payload.get("steps") if isinstance(payload, dict) else None) or []:
        if isinstance(step, dict) and step.get("tool") in LOAD_TOOLS and step.get("status") != "error":
            code = str(step.get("detail") or "").split("/", 1)[0].strip()
            if code and code not in out:
                out.append(code)
    return out


def on_answer(db: Session, me: CurrentUser | None, message: Any, info: Any) -> None:  # noqa: ARG001
    """一轮答完（对话那块叫）：记下这条回答加载过哪些技能。"""
    if me is None:
        return
    for code in loaded_codes(getattr(message, "payload", None)):
        s = by_code(db, me.company_id, code)
        if s is None:
            continue
        seen = db.scalar(select(func.count()).select_from(SkillUse).where(
            SkillUse.skill_id == s.id, SkillUse.message_id == message.id))
        if not seen:
            db.add(SkillUse(skill_id=s.id, company_id=me.company_id, message_id=message.id, user_id=me.id,
                            version=s.version, at=utcnow()))


def usage(db: Session, company_id: uuid.UUID, days: int = 7, only: uuid.UUID | None = None) -> dict[uuid.UUID, tuple[int, int]]:
    """每个技能这段时间被加载几次；用了它的回答里被点「没帮上」的有几条。"""
    from app.modules.chat.models import QaMessage

    since = utcnow() - timedelta(days=days)
    q = select(SkillUse.skill_id, SkillUse.message_id).where(SkillUse.company_id == company_id, SkillUse.at >= since)
    if only is not None:
        q = q.where(SkillUse.skill_id == only)
    rows = db.execute(q).all()
    message_ids = list({m for _, m in rows})
    bad: set[uuid.UUID] = set()
    for at in range(0, len(message_ids), 500):
        bad |= set(db.scalars(select(QaMessage.id).where(QaMessage.id.in_(message_ids[at:at + 500]),
                                                         QaMessage.helpful.is_(False))).all())
    out: dict[uuid.UUID, tuple[int, int]] = {}
    for skill_id in {s for s, _ in rows}:
        mine = [m for s, m in rows if s == skill_id]
        out[skill_id] = (len(mine), len({m for m in mine if m in bad}))
    return out
