"""试改法：这一次问答里临时生效的那条改法（老系统 EvoOverlay），和词表提示怎么交给模型。

只有后台「试改法」问的那几问会带上（``trying(...)`` 里面开始的那一轮），员工的问答完全不受影响：
改法放在 contextvar 里，这一轮回答的后台任务、它丢到线程里做的事都带着同一份，别的请求看不到；
也不经过请求体，网页那边传不进来。测试题每题一条临时对话、一个自己的工作文件夹，不会串到别人那里。

- 别名：附给模型的「说法对照」里多一条；
- 技能：这条对话的工作文件夹里，那个技能的 SKILL.md 多加要试的那几行；
- 公司规则：这条对话的 .goosehints（系统规矩）里多一条规则。
"""
from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.modules.evolve import hints
from app.modules.evolve.plan import Change


@dataclass(frozen=True)
class Trial:
    type: str
    change: Change


_trial: ContextVar[Trial | None] = ContextVar("evolve_trial", default=None)

HINTS_HEAD = "这次问题里的说法，按公司词表对出来的（供你理解问题；和上下文矛盾时以上下文为准；搜资料时用标准说法）："
RULES_HEAD = "公司定的规则（照着做）："


@contextmanager
def trying(trial: Trial | None) -> Iterator[None]:
    token = _trial.set(trial)
    try:
        yield
    finally:
        _trial.reset(token)


def current() -> Trial | None:
    return _trial.get()


def skill_block(add: str, code: str | None = None) -> str:
    """技能正文后面加的那一段（采用时带上编号，试的时候不带）。"""
    return f"\n\n## 补充{f'（自我改进 {code}）' if code else ''}\n- {add}"


def with_rule(text: str, rule: str) -> str:
    """在规矩全文里加一条公司规则：已经有「公司定的规则」那一段就并进去，没有就在最后写一段。"""
    if RULES_HEAD + "\n" in text:
        return text.replace(RULES_HEAD + "\n", f"{RULES_HEAD}\n- {rule}\n", 1)
    return f"{text.rstrip()}\n\n{RULES_HEAD}\n- {rule}\n"


def prompt_context(db: Session, me: CurrentUser, session: Any, body: dict[str, Any]) -> str | None:  # noqa: ARG001
    """每一问之前：问题里的叫法对到公司的标准说法，附给模型。"""
    question = body.get("question")
    if not isinstance(question, str) or not question.strip():
        return None
    # 客户名单不给没有内部问答权限的人（客户自己来问时）
    terms = hints.entries(db, customers=me.has("qa.internal") and not me.is_customer)
    t = current()
    if t is not None and t.type == "alias" and t.change.get("value"):
        terms.append(hints.TermEntry("常用说法", t.change["value"], tuple(t.change.get("aliases") or [])))
    text = hints.build(question, terms)
    return f"{HINTS_HEAD}\n{text}" if text else None


def prepare_workdir(db: Session, me: CurrentUser, session: Any, body: dict[str, Any], cwd: Any) -> None:  # noqa: ARG001
    """试技能、试公司规则：在技能那块写好的文件上再加一笔。平时什么都不做。"""
    t = current()
    if t is None or t.type not in ("skill", "rule"):
        return
    from app.goose.workdir import as_workdir
    from app.modules.skills import files, service as skills

    wd = as_workdir(cwd)
    if t.type == "rule":
        wd.write_files({skills.HINTS_FILE: with_rule(skills.rules_text(db, me), t.change.get("text") or "")})
        return
    sid = uuid.UUID(str(t.change.get("skillId")))
    s = next((x for x in skills.session_skills(db, me, body) if x.id == sid), None)
    if s is not None:
        note = f"{s.name}：{s.description}" if s.name else s.description
        wd.write_files({f"{skills.SKILLS_SUBDIR.as_posix()}/{s.code}/SKILL.md":
                        files.for_goose(s.code, note, s.body + skill_block(t.change.get("add") or ""))})


def wire() -> None:
    """接到对话那块上。反复调没关系。"""
    from app.modules.chat import service as chat
    from app.modules.skills import router as skills_router

    # 技能那块要先把文件写好，这里才能在上面加：先让它登记（它自己启动时再登记一遍也不会重复）
    skills_router.wire()
    chat.register_workdir_prep(prepare_workdir)
    chat.register_prompt_context(prompt_context)
