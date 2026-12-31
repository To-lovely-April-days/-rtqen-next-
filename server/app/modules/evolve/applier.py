"""「采用」和「撤回」（老系统 Quality/EvoApplier.cs）：把改法真的改上去——别名进词表、技能加一版、公司规则加一行、
记忆记到那个人那里；改之前的样子记在 before 里，撤回时照着恢复。
采用时把错题存成测试题、把错题标成已处理（要告诉提问人的照旧会告诉）。

这里只改会话里的对象，**不提交**：调用的地方一起提交，要么全成、要么全不成。
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import new_id, utcnow
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser
from app.modules.chat.models import QaMessage
from app.modules.evolve import plan
from app.modules.evolve.models import DECIDABLE, Improvement, ImprovementStatus
from app.modules.evolve.overlay import skill_block
from app.modules.lit_tasks.plan import clip
from app.modules.memory import guard, service as memory
from app.modules.memory.models import UserMemory
from app.modules.quality.models import AnswerIssue, EvalQuestion, IssueStatus
from app.modules.quality.service import next_code
from app.modules.skills import files
from app.modules.skills.models import AssistantSkill, AssistantSkillVersion
from app.modules.vocab.match import split_aliases
from app.modules.vocab.models import VocabTerm

COMMON_TERM = "common_term"
COMPANY_RULES = "assistant.company_rules"
MAX_ALIASES = 500                       # 词表那一栏最多这么长（和词表那块一样）
NOBODY = uuid.UUID(int=0)


def company_rules(db: Session) -> list[str]:
    return plan.rules(runtime_config.get_str(db, COMPANY_RULES, ""))


def _uuid(v: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(v)) if v else None
    except ValueError:
        return None


def common_term(db: Session, value: str | None) -> VocabTerm | None:
    return db.scalar(select(VocabTerm).where(VocabTerm.vocab_key == COMMON_TERM, VocabTerm.value == value))


def skill_of(db: Session, company_id: uuid.UUID, skill_id: Any) -> AssistantSkill | None:
    sid = _uuid(skill_id)
    return None if sid is None else db.scalar(select(AssistantSkill).where(
        AssistantSkill.id == sid, AssistantSkill.company_id == company_id))


# ── 采用 ────────────────────────────────────────────────

def _adopt_alias(db: Session, c: plan.Change) -> dict[str, Any]:
    term = common_term(db, c["value"])
    names = split_aliases(term.aliases) if term is not None else []
    added = [a for a in c["aliases"] if a not in names]
    text = "、".join([*names, *added])
    if len(text) > MAX_ALIASES:
        raise ApiError.rule("EVO_ALIAS_FULL", f"「{c['value']}」的别名太多，放不下了。先到词表里删掉几个再采用。")
    if term is None:
        top = db.scalar(select(func.max(VocabTerm.sort_order)).where(VocabTerm.vocab_key == COMMON_TERM))
        term = VocabTerm(id=new_id(), vocab_key=COMMON_TERM, value=c["value"], aliases=text, is_active=True,
                         sort_order=0 if top is None else top + 1)
        db.add(term)
        return {"termId": str(term.id), "created": True, "added": added}
    before = {"termId": str(term.id), "created": False, "aliases": term.aliases, "added": added, "active": term.is_active}
    term.aliases = text or None
    term.is_active = True
    return before


def _skill_version(db: Session, s: AssistantSkill, note: str, by: uuid.UUID | None) -> None:
    s.version += 1
    s.updated_at, s.updated_by_id = utcnow(), by
    db.add(AssistantSkillVersion(skill_id=s.id, version=s.version, name=s.name, description=s.description, body=s.body,
                                 note=note, edited_by_id=by, edited_at=s.updated_at))


def _adopt_skill(db: Session, imp: Improvement, c: plan.Change, by: uuid.UUID | None) -> dict[str, Any]:
    s = skill_of(db, imp.company_id, c["skillId"])
    if s is None:
        raise ApiError.rule("EVO_SKILL", "要改的技能已经不在了")
    block = skill_block(c["add"], imp.code)
    if files.length(s.body + block) > files.MAX_BODY:
        raise ApiError.rule("SKILL_LONG", f"加上这几行，技能「{s.name}」的正文就超过 {files.MAX_BODY} 字了，"
                                          "本地模型看不完。先到「技能管理」里压短再采用。")
    untouched = s.updated_by_id is None             # 系统自带、没人改过的：撤回后还让系统接着更新它
    s.body += block
    _skill_version(db, s, f"自我改进 {imp.code}", by)
    return {"skillId": str(s.id), "block": block, "version": s.version, "untouched": untouched}


def _adopt_rule(db: Session, c: plan.Change, by: uuid.UUID | None) -> dict[str, Any]:
    lines = company_rules(db)
    if c["text"] in lines:
        return {}                                   # 本来就有这条：撤回时也不该把它拿掉
    runtime_config.set_value(db, COMPANY_RULES, "\n".join([*lines, c["text"]]), by)
    return {"rule": c["text"]}


def _adopt_memory(db: Session, imp: Improvement, c: plan.Change) -> dict[str, Any]:
    owner = db.scalar(select(AppUser).where(AppUser.id == _uuid(c["userId"]), AppUser.company_id == imp.company_id))
    if owner is None or not owner.is_active:
        raise ApiError.rule("EVO_USER", "这个人的账号已经停用或不在了，记不了")
    why = guard.reject(c["text"])
    if why is not None:
        raise ApiError.rule("MEMORY_REJECTED", why)
    if db.scalar(select(UserMemory.id).where(UserMemory.user_id == owner.id, UserMemory.text == c["text"]).limit(1)):
        return {}                                   # 他自己已经记过一样的
    n = db.scalar(select(func.count()).select_from(UserMemory).where(UserMemory.user_id == owner.id)) or 0
    if n >= memory.max_items(db):
        raise ApiError.rule("MEMORY_FULL", f"{owner.display_name}的记忆已经满了，要他自己先删掉几条")
    now = utcnow()
    m = UserMemory(id=new_id(), user_id=owner.id, kind=guard.normalize_kind(c["kind"]), text=c["text"], source="manual",
                   created_at=now, updated_at=now)
    db.add(m)
    return {"memoryId": str(m.id)}


def _save_question(db: Session, imp: Improvement, issues: list[AnswerIssue], by: uuid.UUID | None) -> None:
    """错题存成测试题：写了应该查到什么或答案要点才存，不然存了也判不了对错。"""
    if not (imp.expect_doc or imp.expect_point):
        return
    for i in issues:
        question = db.scalar(select(QaMessage.question).where(QaMessage.id == i.message_id))
        if i.eval_question_id is not None or not question:
            continue
        codes = set(db.scalars(select(EvalQuestion.code).where(EvalQuestion.company_id == imp.company_id)).all())
        q = EvalQuestion(id=new_id(), company_id=imp.company_id, code=next_code(codes), question=clip(question, 1000),
                         expect_docs=[imp.expect_doc] if imp.expect_doc else [],
                         expect_points=[imp.expect_point] if imp.expect_point else [],
                         source="issue", issue_id=i.id, created_by_id=by or NOBODY, created_at=utcnow())
        db.add(q)
        i.eval_question_id = imp.eval_question_id = q.id
        return


def adopt(db: Session, imp: Improvement, by: uuid.UUID | None, *, auto: bool = False) -> None:
    if imp.status not in DECIDABLE:
        raise ApiError.rule("EVO_STATE", "这条改法现在不能采用")
    c = plan.clean(imp.type, imp.change or {})
    if imp.type not in plan.TYPES:
        raise ApiError.rule("EVO_TYPE", "不认识的改法类型")
    if c is None:
        raise ApiError.rule("EVO_CHANGE", "改法写得不完整")
    if imp.type == "alias":
        before = _adopt_alias(db, c)
    elif imp.type == "skill":
        before = _adopt_skill(db, imp, c, by)
    elif imp.type == "rule":
        before = _adopt_rule(db, c, by)
    else:
        before = _adopt_memory(db, imp, c)
    now = utcnow()
    imp.before, imp.status, imp.auto, imp.decided_by_id, imp.decided_at = before, ImprovementStatus.ADOPTED, auto, by, now
    imp.error = None

    issues = list(db.scalars(select(AnswerIssue).where(AnswerIssue.id.in_(imp.issue_uuids()),
                                                       AnswerIssue.company_id == imp.company_id)
                             .order_by(AnswerIssue.created_at)).all())
    _save_question(db, imp, issues, by)
    for i in issues:
        if i.status != IssueStatus.OPEN:
            continue
        i.status = IssueStatus.RESOLVED
        i.category = i.category or imp.category
        i.resolve_note = clip(f"按改法 {imp.code} 改了：{imp.title}", 200)
        i.resolved_at, i.resolved_by_id, i.seen_at = now, by, None
    db.flush()


# ── 撤回 ────────────────────────────────────────────────

def _revert_alias(db: Session, b: dict[str, Any]) -> None:
    tid = _uuid(b.get("termId"))
    term = db.get(VocabTerm, tid) if tid is not None else None
    if term is None:
        return
    added = b.get("added") or []
    left = [a for a in split_aliases(term.aliases) if a not in added]
    if b.get("created"):
        if left:                                    # 后来又有人往这个说法里加了别的别名：只拿掉这次加的
            term.aliases = "、".join(left)
        else:
            term.is_active = False
        return
    term.aliases = "、".join(left) or None
    if b.get("active") is False and term.aliases == (b.get("aliases") or None):
        term.is_active = False


def _revert_skill(db: Session, imp: Improvement, b: dict[str, Any], by: uuid.UUID | None) -> None:
    s = skill_of(db, imp.company_id, b.get("skillId"))
    block = b.get("block") or ""
    if s is None or not block:
        return
    if block not in s.body:
        if (imp.change or {}).get("add") and imp.change["add"] in s.body:
            raise ApiError.rule("EVO_SKILL_EDITED", f"技能「{s.name}」采用以后又被人改过，对不上当时加的那一段，没法自动撤回。"
                                                    "请到「技能管理」里把那几行删掉，再点撤回。")
        return                                      # 那几行已经不在了
    alone = s.version == b.get("version")
    s.body = s.body.replace(block, "", 1)
    _skill_version(db, s, f"撤回自我改进 {imp.code}", by)
    if alone and b.get("untouched"):
        s.updated_by_id = None


def revert(db: Session, imp: Improvement, by: uuid.UUID | None) -> None:
    if imp.status != ImprovementStatus.ADOPTED:
        raise ApiError.rule("EVO_STATE", "只有采用了的改法能撤回")
    b = imp.before if isinstance(imp.before, dict) else {}
    if imp.type == "alias":
        _revert_alias(db, b)
    elif imp.type == "skill":
        _revert_skill(db, imp, b, by)
    elif imp.type == "rule" and b.get("rule"):
        runtime_config.set_value(db, COMPANY_RULES, "\n".join(r for r in company_rules(db) if r != b["rule"]), by)
    elif imp.type == "memory" and _uuid(b.get("memoryId")):
        m = db.get(UserMemory, _uuid(b["memoryId"]))
        if m is not None:
            db.delete(m)
    imp.status = ImprovementStatus.REVERTED
    imp.reverted_at = utcnow()
    db.flush()
