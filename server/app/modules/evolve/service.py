"""后台「自我改进」页面要的东西（老系统 EvolveController）：总览、改动记录、一条改法、采用 / 不采用 / 改一下再测 / 撤回。"""
from __future__ import annotations

import uuid
from collections import Counter
from datetime import timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser
from app.modules.chat.models import QaMessage, QaSession
from app.modules.evolve import applier, plan
from app.modules.evolve.models import DECIDABLE, PENDING, Improvement, ImprovementStatus
from app.modules.lit_tasks.plan import clip
from app.modules.memory import guard
from app.modules.quality.models import AnswerIssue, EvalQuestion, EvalResult, EvalRun, EvalRunStatus, IssueSource
from app.modules.quality import visible
from app.modules.quality.service import CONFIG_EVAL_USER, earlier_payloads

KEY_AUTO = "evo.auto"             # suggest 只提建议（默认）；alias 别名这种小改动测试没变差就自动上线
KEY_NIGHTLY = "evo.nightly"       # 每晚自动找改法、试改法、跑一遍测试题：on / off（默认 on）
runtime_config.register_defaults({KEY_AUTO: "suggest", KEY_NIGHTLY: "on"})


def _iso(t) -> str | None:
    return t.isoformat() if t is not None else None


def _names(db: Session, ids: list[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    want = list({i for i in ids if i is not None})
    if not want:
        return {}
    return {i: n for i, n in db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(want)))}


def last_run_as(db: Session, company_id: uuid.UUID) -> str:
    """用哪个账号问测试题：系统设置里的测试账号；没配就用最近一次「跑一遍」用的账号。"""
    name = runtime_config.get_str(db, CONFIG_EVAL_USER, "").strip()
    return name or db.scalar(select(EvalRun.run_as).where(EvalRun.company_id == company_id)
                             .order_by(EvalRun.started_at.desc()).limit(1)) or ""


def settings_view(db: Session, me: CurrentUser) -> dict[str, Any]:
    return {"auto": runtime_config.get_str(db, KEY_AUTO, "suggest").strip(),
            "nightly": runtime_config.get_str(db, KEY_NIGHTLY, "on").strip(),
            "evalUser": last_run_as(db, me.company_id) or None}


def _row(i: Improvement) -> dict[str, Any]:
    return {"id": str(i.id), "code": i.code, "type": i.type, "title": i.title, "status": i.status,
            "issues": len(i.issue_ids or []), "createdAt": _iso(i.created_at), "testedAt": _iso(i.tested_at),
            "error": i.error, "better": plan.count(i.test, "better"), "worse": plan.count(i.test, "worse"),
            "note": plan.note(i.test)}


def _ratio(ok: int, total: int) -> float | None:
    return round(100.0 * ok / total, 1) if total else None


def overview(db: Session, me: CurrentUser, days: int, doing: str | None) -> dict[str, Any]:
    now = utcnow()
    start = now - timedelta(days=days)

    collected, feedback, causes = db.execute(select(
        func.count(), func.count(case((AnswerIssue.source == IssueSource.FEEDBACK, 1))), func.count(AnswerIssue.category),
    ).where(AnswerIssue.company_id == me.company_id, AnswerIssue.created_at >= start)).one()

    imps = db.scalars(select(Improvement).where(Improvement.company_id == me.company_id)
                      .order_by(Improvement.created_at.desc())).all()
    recent = [i for i in imps if i.created_at >= start]
    by_type = Counter(i.type for i in recent)
    pending = [i for i in imps if i.status in PENDING]

    runs = db.scalars(select(EvalRun).where(EvalRun.company_id == me.company_id, EvalRun.status == EvalRunStatus.DONE)
                      .order_by(EvalRun.started_at.desc()).limit(12)).all()
    ask = None
    if runs:
        asks = db.scalars(select(EvalResult.ask_ok).join(EvalQuestion, EvalQuestion.id == EvalResult.question_id)
                          .where(EvalResult.run_id == runs[0].id, EvalQuestion.expect_ask.is_(True))).all()
        ask = _ratio(sum(1 for a in asks if a), len(asks))
    questions = db.scalar(select(func.count()).select_from(EvalQuestion).where(
        EvalQuestion.company_id == me.company_id, EvalQuestion.is_active.is_(True))) or 0
    week = db.execute(select(AnswerIssue.category, func.count()).where(
        AnswerIssue.company_id == me.company_id, AnswerIssue.created_at >= now - timedelta(days=7))
        .group_by(AnswerIssue.category)).all()

    return {
        "days": days,
        "loop": {
            "collected": collected, "feedback": feedback, "system": collected - feedback, "causes": causes,
            "proposed": len(recent), "byType": {t: by_type.get(t, 0) for t in plan.TYPES},
            "passed": sum(1 for i in recent if i.test is not None and plan.count(i.test, "worse") == 0
                          and i.status != ImprovementStatus.TESTING),
            "pending": len(pending),
            "adopted": sum(1 for i in imps if i.status == ImprovementStatus.ADOPTED and i.decided_at and i.decided_at >= start),
        },
        "pending": [_row(i) for i in pending],
        "eval": {
            "questions": questions,
            "runs": [{"id": str(r.id), "startedAt": _iso(r.started_at), "changes": r.changes,
                      "retrieval": _ratio(r.retrieval_ok, r.retrieval_total),
                      "answer": _ratio(r.answer_ok, r.answer_total)} for r in reversed(runs)],
            "ask": ask,
        },
        "marks": [{"code": i.code, "at": _iso(i.decided_at), "reverted": i.status == ImprovementStatus.REVERTED}
                  for i in imps if i.decided_at is not None
                  and i.status in (ImprovementStatus.ADOPTED, ImprovementStatus.REVERTED)],
        "week": [{"category": c, "n": n} for c, n in sorted(week, key=lambda r: -r[1])],
        "settings": settings_view(db, me),
        "doing": doing,
    }


def history(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """定过的（采用、撤回了的、没采用的）：改动记录。"""
    rows = db.scalars(select(Improvement).where(
        Improvement.company_id == me.company_id,
        Improvement.status.in_((ImprovementStatus.ADOPTED, ImprovementStatus.REVERTED, ImprovementStatus.REJECTED)))
        .order_by(func.coalesce(Improvement.decided_at, Improvement.created_at).desc()).limit(200)).all()
    names = _names(db, [r.decided_by_id for r in rows])
    return [{"id": str(i.id), "code": i.code, "type": i.type, "title": i.title, "status": i.status,
             "decidedAt": _iso(i.decided_at), "revertedAt": _iso(i.reverted_at), "auto": i.auto,
             "by": "自动" if i.auto else names.get(i.decided_by_id), "gain": plan.gain(i.test)} for i in rows]


def _current(db: Session, i: Improvement, change: plan.Change) -> dict[str, Any] | None:
    """改之前的样子（界面像改文件一样标出加了哪几行）。"""
    if i.type == "alias":
        t = applier.common_term(db, change["value"])
        return None if t is None else {"value": t.value, "aliases": t.aliases, "isActive": t.is_active}
    if i.type == "skill":
        s = applier.skill_of(db, i.company_id, change["skillId"])
        return None if s is None else {"name": s.name, "version": s.version, "body": s.body}
    if i.type == "rule":
        return {"rules": applier.company_rules(db)}
    return None


def _test_view(db: Session, test: Any, private: bool) -> Any:
    """试改法的结果。用到了没分享的（跑的时候分享着、后来收回也算）的那几题，回答不给。"""
    if not isinstance(test, dict) or not isinstance(test.get("rows"), list):
        return test
    rows = [r for r in test["rows"] if isinstance(r, dict)]
    gone = visible.private_docs(db, {x for r in rows for x in r.get("docIds") or []})
    out = []
    for r in rows:
        r = dict(r)
        ids = r.pop("docIds", None) or []
        if private or any(x in gone for x in ids):
            r["answer"] = visible.HIDDEN_VALUE
        out.append(r)
    return {**test, "rows": out}


def item(db: Session, me: CurrentUser, item_id: uuid.UUID, doing: str | None) -> dict[str, Any]:
    i = db.scalar(select(Improvement).where(Improvement.id == item_id, Improvement.company_id == me.company_id))
    if i is None:
        raise ApiError.not_found("NOT_FOUND", "这条改法找不到了")
    src = db.execute(select(AnswerIssue, QaMessage, QaSession.user_id)
                     .join(QaMessage, QaMessage.id == AnswerIssue.message_id)
                     .join(QaSession, QaSession.id == QaMessage.session_id)
                     .where(AnswerIssue.id.in_(i.issue_uuids()), AnswerIssue.company_id == me.company_id)
                     .order_by(AnswerIssue.created_at)).all()
    names = _names(db, [x.reporter_id or asker for x, _, asker in src])
    # 别人的回答按看的人的权限裁过再给；有看不了的，由它写出来的判断和事实也不给
    earlier = {m.id: earlier_payloads(db, m) for _, m, _ in src}
    answers = {m.id: visible.for_viewer(db, me, m.payload, m.answer, earlier[m.id])[1] for _, m, _ in src}
    private = visible.uses_private(db, [p for _, m, _ in src for p in (m.payload, *earlier[m.id])]) \
        or any(a == visible.HIDDEN_ANSWER for a in answers.values())
    change = plan.full(i.change)
    code = db.scalar(select(EvalQuestion.code).where(EvalQuestion.id == i.eval_question_id)) if i.eval_question_id else None
    return {
        "id": str(i.id), "code": i.code, "type": i.type, "title": i.title, "status": i.status, "diagnosis": visible.HIDDEN_VALUE if private else i.diagnosis,
        "category": i.category, "expectDoc": None if private else i.expect_doc,
        "expectPoint": None if private else i.expect_point, "error": i.error, "auto": i.auto,
        "createdAt": _iso(i.created_at), "testedAt": _iso(i.tested_at), "decidedAt": _iso(i.decided_at),
        "revertedAt": _iso(i.reverted_at), "evalQuestion": code, "change": change, "evidence": [] if private else i.evidence, "test": _test_view(db, i.test, private),
        "current": _current(db, i, change),
        "sources": [{"id": str(x.id), "question": m.question, "answer": clip(answers[m.id] or "", 300), "comment": x.comment,
                     "createdAt": _iso(x.created_at), "reason": plan.reason_label(x.reason) if x.reason else None,
                     "who": names.get(x.reporter_id or asker, "同事") if x.source == IssueSource.FEEDBACK else "系统发现"}
                    for x, m, asker in src],
        "doing": doing,
    }


# ── 动手的 ───────────────────────────────────────────────

def log(action: str, me: CurrentUser, i: Improvement | None = None) -> None:
    write_audit(action, user=me, target_type="improvement", target_id=i.id if i is not None else None,
                detail=None if i is None else {"code": i.code, "type": i.type, "title": i.title})


def _load(db: Session, me: CurrentUser, item_id: uuid.UUID) -> Improvement:
    # 锁住这一行：两个管理员同时点，后一个看到的是前一个改完的样子
    i = db.scalar(select(Improvement).where(Improvement.id == item_id, Improvement.company_id == me.company_id)
                  .with_for_update())
    if i is None:
        raise ApiError.rule("EVO_NOT_FOUND", "这条改法找不到了")
    return i


def retest(db: Session, me: CurrentUser, item_id: uuid.UUID, change: dict[str, Any] | None, expect_doc: str | None,
           expect_point: str | None) -> dict[str, str]:
    """改一下再测：改了内容就按新的再试一遍（后台看到「排着等试」的就会去试）。"""
    i = _load(db, me, item_id)
    if i.status not in DECIDABLE:
        raise ApiError.rule("EVO_STATE", "这条改法现在不能再测")
    if change is not None:
        old = plan.full(i.change)
        # 技能、记忆的对象不让改（只改内容）
        fixed = {k: old[k] for k in ("skillId", "skillName", "userId", "userName")}
        new = plan.clean(i.type, {**change, **fixed})
        if new is None:
            raise ApiError.rule("EVO_CHANGE", "改法写得不完整")
        why = guard.reject(new["text"]) if i.type == "memory" else None
        if why is not None:
            raise ApiError.rule("MEMORY_REJECTED", why)
        i.change = new
        i.title = clip(plan.title(i.type, new), 300)
    if expect_doc and expect_doc.strip():
        i.expect_doc = clip(expect_doc.strip(), 80)
    if expect_point and expect_point.strip():
        i.expect_point = clip(expect_point.strip(), 80)
    i.error = None
    i.status = ImprovementStatus.READY if i.type == "memory" else ImprovementStatus.PROPOSED      # 记忆不拿测试题试
    db.commit()
    log("evolve.retest", me, i)
    return {"status": i.status}


def adopt(db: Session, me: CurrentUser, item_id: uuid.UUID) -> dict[str, str]:
    i = _load(db, me, item_id)
    applier.adopt(db, i, me.id)
    db.commit()
    log("evolve.adopt", me, i)
    return {"status": i.status}


def _reject(i: Improvement, me: CurrentUser) -> None:
    i.status, i.decided_by_id, i.decided_at = ImprovementStatus.REJECTED, me.id, utcnow()


def reject(db: Session, me: CurrentUser, item_id: uuid.UUID) -> dict[str, str]:
    i = _load(db, me, item_id)
    if i.status not in PENDING:
        raise ApiError.rule("EVO_STATE", "这条改法已经定过了")
    _reject(i, me)
    db.commit()
    log("evolve.reject", me, i)
    return {"status": i.status}


def revert(db: Session, me: CurrentUser, item_id: uuid.UUID) -> dict[str, str]:
    i = _load(db, me, item_id)
    applier.revert(db, i, me.id)
    db.commit()
    log("evolve.revert", me, i)
    return {"status": i.status}


MAX_WHY = 3            # 「全部按建议处理」没成的，最多写出几条的原因


def accept_suggested(db: Session, me: CurrentUser) -> dict[str, Any]:
    """全部按建议处理：测试没变差、有变对的采用，变差的不采用；没变化的留着等你看。
    有一条采用不了（比如技能已经删了）不耽误别的，它留在「等你定」里。处理完再把没成的和原因作为出错返回：
    界面成功时只写「按建议处理了」，不看返回内容；出错才会把原因显示给人看。"""
    ids = db.scalars(select(Improvement.id).where(
        Improvement.company_id == me.company_id, Improvement.status == ImprovementStatus.READY)
        .order_by(Improvement.created_at)).all()
    adopted, rejected, failed = 0, 0, []
    for item_id in ids:
        i = _load(db, me, item_id)
        if i.status != ImprovementStatus.READY:
            continue
        code, title = i.code, i.title
        try:
            if plan.count(i.test, "worse") > 0:
                _reject(i, me)
                rejected += 1
            elif plan.count(i.test, "better") > 0:
                applier.adopt(db, i, me.id)
                adopted += 1
            db.commit()
        except ApiError as e:
            db.rollback()
            failed.append({"code": code, "title": title, "message": e.message})
    write_audit("evolve.accept_suggested", user=me, target_type="improvement",
                detail={"adopted": adopted, "rejected": rejected, "failed": [f["code"] for f in failed]})
    if failed:
        raise ApiError.rule("EVO_PARTLY", _partly(adopted, rejected, failed), adopted=adopted, rejected=rejected,
                            failed=failed)
    return {"adopted": adopted, "rejected": rejected}


def _partly(adopted: int, rejected: int, failed: list[dict[str, str]]) -> str:
    """「采用了 2 条，不采用 1 条。1 条没采用成：E-004 …（要改的技能已经不在了）」。列表里只看得到标题，所以带上标题。"""
    done = "，".join(f"{word} {n} 条" for word, n in (("采用了", adopted), ("不采用", rejected)) if n)
    why = "；".join(f"{f['code']} {clip(f['title'], 30)}（{f['message'].rstrip('。')}）" for f in failed[:MAX_WHY])
    more = f"；另外 {len(failed) - MAX_WHY} 条点进去采用能看到原因" if len(failed) > MAX_WHY else ""
    return (done + "。" if done else "") + f"{len(failed)} 条没采用成：{why}{more}。"


def save_settings(db: Session, me: CurrentUser, auto: str | None, nightly: str | None) -> dict[str, Any]:
    if auto in ("suggest", "alias"):
        runtime_config.set_value(db, KEY_AUTO, auto, me.id)
    if nightly in ("on", "off"):
        runtime_config.set_value(db, KEY_NIGHTLY, nightly, me.id)
    db.commit()
    write_audit("evolve.settings", user=me, target_type="improvement", detail={"auto": auto, "nightly": nightly})
    return settings_view(db, me)


# ── 意图识别小模型：新系统里没有了 ──────────────────────────────

INTENT_TARGET = 1000
INTENT_GONE = "新系统里怎么处理一句话由 goose 和大模型自己定，没有意图识别小模型了，所以不再攒训练例子。"


def intent_summary() -> dict[str, Any]:
    """老系统在这里攒「一句话该怎么处理」的训练例子。没有这个小模型了：都是 0，附上说明。"""
    return {"target": INTENT_TARGET, "usable": 0, "confirmed": 0, "unconfirmed": 0, "excluded": 0, "routes": [],
            "tools": [], "since": None, "message": INTENT_GONE}
