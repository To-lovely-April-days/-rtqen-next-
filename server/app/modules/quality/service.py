"""回答质量：答得不好的问题单（员工反馈 + 系统发现）、测试题。只看本公司的。

和对话那块怎么接（在 router.py 的 ``on_startup`` 里登记）：
- ``on_answer``：一轮答完时，查了资料却一条没用上 → NoEvidence；有数字在原文里核对不上 → Unverified（老系统一样）；
- ``on_feedback``：点了「没帮上」→ 建（或重开）Feedback 问题单；改回「有帮助」→ 撤掉还没处理的那条。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser, Department
from app.modules.chat.models import QaMessage, QaSession
from app.modules.quality import logic, visible
from app.modules.quality.models import (AnswerIssue, EvalQuestion, EvalResult, EvalRun, EvalRunStatus, IssueSource,
                                        IssueStatus)

CATEGORIES = ("missing", "parse", "alias", "crowded", "model", "not_issue")
CONFIG_EVAL_USER = "quality.eval_user"
CONFIG_SCORE_THRESHOLD = "retrieval.score_threshold"
# 跑测试题时用的终端号：操作记录里带着它，使用统计按它把这些提问排除掉
EVAL_TERMINAL = "eval-runner"

# 快照里别的块想加的数：fn(db, me) -> {"count.xxx": "42"}（别名、术语这两项这里自己数，不用登记）
_snapshot_counts: list[Callable[[Session, CurrentUser], dict[str, str]]] = []


def register_snapshot_counts(fn: Callable[[Session, CurrentUser], dict[str, str]]) -> None:
    if fn not in _snapshot_counts:
        _snapshot_counts.append(fn)


# ── 对话那块叫过来的 ───────────────────────────────────────

def _system_issue(db: Session, company_id: uuid.UUID, message_id: uuid.UUID, source: str) -> None:
    exists = db.scalar(select(AnswerIssue.id).where(AnswerIssue.message_id == message_id, AnswerIssue.source == source))
    if exists is None:
        db.add(AnswerIssue(company_id=company_id, message_id=message_id, source=source, created_at=utcnow()))


def on_answer(db: Session, me: CurrentUser | None, message: QaMessage, info: Any) -> None:
    """一轮答完：系统自己发现的问题进「回答质量」。跑测试题的那些提问不记（临时对话问完就删）。"""
    if me is not None and me.terminal_id == EVAL_TERMINAL:
        return
    company_id = me.company_id if me is not None else db.scalar(
        select(QaSession.company_id).where(QaSession.id == message.session_id))
    if company_id is None:
        return
    if getattr(info, "no_evidence", False):
        _system_issue(db, company_id, message.id, IssueSource.NO_EVIDENCE)
    if getattr(info, "unverified", False):
        _system_issue(db, company_id, message.id, IssueSource.UNVERIFIED)
    db.flush()


def on_feedback(db: Session, me: CurrentUser, message: QaMessage, helpful: bool, reason: str | None,
                comment: str | None, notify: bool) -> None:
    """有帮助 / 没帮上。没帮上的进后台等管理员处理；改回「有帮助」就撤掉还没处理的那条。"""
    issue = db.scalar(select(AnswerIssue).where(
        AnswerIssue.message_id == message.id, AnswerIssue.source == IssueSource.FEEDBACK))
    if helpful:
        if issue is not None and issue.status == IssueStatus.OPEN:
            db.delete(issue)
        return
    if issue is None:
        company_id = db.scalar(select(QaSession.company_id).where(QaSession.id == message.session_id)) or me.company_id
        issue = AnswerIssue(company_id=company_id, message_id=message.id, source=IssueSource.FEEDBACK,
                            reporter_id=me.id, status=IssueStatus.OPEN, created_at=utcnow())
        db.add(issue)
    issue.reason = reason
    issue.comment = comment or None
    issue.notify = bool(notify)
    if issue.status != IssueStatus.OPEN:
        issue.status = IssueStatus.OPEN
        issue.resolved_at = None
        issue.seen_at = None


# ── 概况 ────────────────────────────────────────────────

def _count(db: Session, stmt) -> int:
    return int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)


def summary(db: Session, me: CurrentUser, days: int) -> dict[str, Any]:
    start = utcnow() - timedelta(days=days)
    prev_start = start - timedelta(days=days)

    def msgs(*where):
        return select(QaMessage.id).join(QaSession, QaSession.id == QaMessage.session_id).where(
            QaSession.company_id == me.company_id, *where)

    def issues(*where) -> int:
        return int(db.scalar(select(func.count()).select_from(AnswerIssue).where(
            AnswerIssue.company_id == me.company_id, *where)) or 0)

    users = int(db.scalar(select(func.count(func.distinct(QaSession.user_id))).select_from(QaMessage)
                          .join(QaSession, QaSession.id == QaMessage.session_id)
                          .where(QaSession.company_id == me.company_id, QaMessage.at >= start)) or 0)
    oldest = db.scalar(select(func.min(AnswerIssue.created_at)).where(
        AnswerIssue.company_id == me.company_id, AnswerIssue.status == IssueStatus.OPEN))
    return {
        "days": days, "answers": _count(db, msgs(QaMessage.at >= start)), "users": users,
        "helpful": _count(db, msgs(QaMessage.at >= start, QaMessage.helpful.is_(True))),
        "notHelpful": _count(db, msgs(QaMessage.at >= start, QaMessage.helpful.is_(False))),
        "prevNotHelpful": _count(db, msgs(QaMessage.at >= prev_start, QaMessage.at < start,
                                          QaMessage.helpful.is_(False))),
        "noEvidence": issues(AnswerIssue.created_at >= start, AnswerIssue.source == IssueSource.NO_EVIDENCE),
        "unverified": issues(AnswerIssue.created_at >= start, AnswerIssue.source == IssueSource.UNVERIFIED),
        "open": issues(AnswerIssue.status == IssueStatus.OPEN),
        "oldestOpen": oldest.isoformat() if oldest is not None else None,
    }


# ── 答错的问题 ────────────────────────────────────────────

def _people(db: Session, ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, tuple[str, str | None]]:
    """编号 →（姓名, 部门）。部门以组织架构里的为准，没有就用账号上冗余存的那个。"""
    wanted = list({i for i in ids if i is not None})
    if not wanted:
        return {}
    users = db.execute(select(AppUser.id, AppUser.display_name, AppUser.department, AppUser.department_id)
                       .where(AppUser.id.in_(wanted))).all()
    dept_ids = [d for _, _, _, d in users if d is not None]
    depts = dict(db.execute(select(Department.id, Department.name).where(Department.id.in_(dept_ids))).all()) if dept_ids else {}
    return {uid: (name, depts.get(did, dept) if did is not None else dept) for uid, name, dept, did in users}


def _iso(t) -> str | None:
    return t.isoformat() if t is not None else None


def list_issues(db: Session, me: CurrentUser, status: str, source: str | None, reason: str | None) -> list[dict[str, Any]]:
    q = (select(AnswerIssue, QaMessage.question, QaSession.user_id)
         .join(QaMessage, QaMessage.id == AnswerIssue.message_id)
         .join(QaSession, QaSession.id == QaMessage.session_id)
         .where(AnswerIssue.company_id == me.company_id))
    if status == "open":
        q = q.where(AnswerIssue.status == IssueStatus.OPEN)
    elif status == "done":
        q = q.where(AnswerIssue.status != IssueStatus.OPEN)
    if source == "feedback":
        q = q.where(AnswerIssue.source == IssueSource.FEEDBACK)
    elif source == "system":
        q = q.where(AnswerIssue.source != IssueSource.FEEDBACK)
    if reason:
        q = q.where(AnswerIssue.reason == reason)
    rows = db.execute(q.order_by(AnswerIssue.created_at.desc()).limit(300)).all()
    people = _people(db, [i.reporter_id or asker for i, _, asker in rows])
    out = []
    for i, question, asker in rows:
        name, dept = people.get(i.reporter_id or asker, (None, None))
        out.append({"id": str(i.id), "source": i.source, "reason": i.reason, "category": i.category,
                    "status": i.status, "createdAt": _iso(i.created_at),
                    "evalQuestionId": str(i.eval_question_id) if i.eval_question_id else None,
                    "question": question, "person": name, "dept": dept})
    return out


def _payload(payload: Any) -> Any:
    if isinstance(payload, str):
        try:
            return json.loads(payload) if payload.strip() else None
        except ValueError:
            return None
    return payload


def earlier_payloads(db: Session, m: QaMessage) -> list[Any]:
    """同一条对话里前几问的 payload（追问时常常直接接着上面的说）。"""
    return list(db.scalars(select(QaMessage.payload).where(
        QaMessage.session_id == m.session_id, QaMessage.id != m.id, QaMessage.at <= m.at,
        QaMessage.payload.is_not(None))).all())


def get_issue(db: Session, me: CurrentUser, issue_id: uuid.UUID) -> dict[str, Any]:
    row = db.execute(select(AnswerIssue, QaMessage, QaSession.user_id)
                     .join(QaMessage, QaMessage.id == AnswerIssue.message_id)
                     .join(QaSession, QaSession.id == QaMessage.session_id)
                     .where(AnswerIssue.id == issue_id, AnswerIssue.company_id == me.company_id)).first()
    if row is None:
        raise ApiError.not_found("NOT_FOUND", "没有这条记录")
    i, m, asker = row
    # 管资料的人不一定看得了回答里引的价格、金额、机密文件：按他自己的权限裁过再给
    earlier = earlier_payloads(db, m)
    payload, answer = visible.for_viewer(db, me, m.payload, m.answer, earlier)
    threshold = runtime_config.get_float(db, CONFIG_SCORE_THRESHOLD, 0.62)
    name, dept = _people(db, [i.reporter_id or asker]).get(i.reporter_id or asker, (None, None))
    return {
        "id": str(i.id), "source": i.source, "reason": i.reason, "comment": i.comment, "notify": i.notify,
        "status": i.status, "category": i.category, "resolveNote": i.resolve_note, "resolvedAt": _iso(i.resolved_at),
        "createdAt": _iso(i.created_at), "evalQuestionId": str(i.eval_question_id) if i.eval_question_id else None,
        "messageId": str(i.message_id), "question": m.question, "answer": answer, "answeredAt": _iso(m.at),
        "payload": _payload(payload), "threshold": threshold, "facts": logic.issue_facts(payload, threshold),
        "person": name, "dept": dept,
    }


def update_issue(db: Session, me: CurrentUser, issue_id: uuid.UUID, category: str | None, status: str | None,
                 note: str | None) -> None:
    i = db.scalar(select(AnswerIssue).where(AnswerIssue.id == issue_id, AnswerIssue.company_id == me.company_id))
    if i is None:
        raise ApiError.not_found("NOT_FOUND", "没有这条记录")
    if category is not None:
        i.category = category if category in CATEGORIES else None
    if note is not None:
        i.resolve_note = note.strip()[:200] or None
    if status in ("resolved", "dismissed", "open"):
        i.status = {"resolved": IssueStatus.RESOLVED, "dismissed": IssueStatus.DISMISSED}.get(status, IssueStatus.OPEN)
        done = i.status != IssueStatus.OPEN
        i.resolved_at = utcnow() if done else None
        i.resolved_by_id = me.id if done else None
        i.seen_at = None
    db.commit()
    write_audit("quality.issue.update", user=me, target_type="answer_issue", target_id=issue_id,
                detail={"category": category, "status": status})


def add_alias(db: Session, me: CurrentUser, alias: str | None, value: str | None, kind: str | None) -> None:
    """当场加别名：问题里的叫法 → 公司的标准说法（老系统 QualityController.AddAlias）。
    标准说法词表里已经有：把叫法并进它的别名（已经有的不重复加）；没有：新建这个取值，带上这个别名。"""
    from app.modules.vocab import service as vocab
    from app.modules.vocab.match import split_aliases
    from app.modules.vocab.models import VocabTerm

    key = kind if kind in ("customer_name", "device_type") else "common_term"
    alias, value = (alias or "").strip(), (value or "").strip()
    if not alias or not value or alias == value:
        raise ApiError.rule("ALIAS_EMPTY", "叫法和标准说法都要填，而且不能一样")
    term = db.scalar(select(VocabTerm).where(VocabTerm.vocab_key == key, VocabTerm.value == value))
    if term is None:
        vocab.add(db, me, key, value, alias)
        return
    names = split_aliases(term.aliases)
    if alias not in names:
        names.append(alias)
    vocab.update_aliases(db, me, term.id, "、".join(names))


# ── 我反馈过的（首页提示「处理好了」）────────────────────────

def resolved_for_me(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """我反馈过、已经处理好、还没看过的。两周以前的不再提。"""
    since = utcnow() - timedelta(days=14)
    rows = db.execute(select(AnswerIssue, QaMessage.question).join(QaMessage, QaMessage.id == AnswerIssue.message_id)
                      .where(AnswerIssue.reporter_id == me.id, AnswerIssue.notify.is_(True),
                             AnswerIssue.status == IssueStatus.RESOLVED, AnswerIssue.seen_at.is_(None),
                             AnswerIssue.resolved_at >= since)
                      .order_by(AnswerIssue.resolved_at.desc()).limit(3)).all()
    return [{"id": str(i.id), "question": q, "note": i.resolve_note, "resolvedAt": _iso(i.resolved_at)} for i, q in rows]


def mark_seen(db: Session, me: CurrentUser, issue_id: uuid.UUID) -> None:
    i = db.scalar(select(AnswerIssue).where(AnswerIssue.id == issue_id, AnswerIssue.reporter_id == me.id))
    if i is None:
        raise ApiError.not_found("NOT_FOUND", "没有这条记录")
    i.seen_at = utcnow()
    db.commit()


# ── 测试题 ───────────────────────────────────────────────

def _codes(db: Session, me: CurrentUser) -> set[str]:
    return set(db.scalars(select(EvalQuestion.code).where(EvalQuestion.company_id == me.company_id)).all())


def next_code(taken: set[str]) -> str:
    best = 0
    for c in taken:
        if c.startswith("Q") and c[1:].isdigit():
            best = max(best, int(c[1:]))
    return f"Q{best + 1:03d}"


def _clean(xs: list[str] | None) -> list[str]:
    out: list[str] = []
    for x in xs or []:
        x = (x or "").strip()
        if x and x not in out:
            out.append(x)
    return out[:20]


def _apply(q: EvalQuestion, body: Any) -> None:
    text = (body.question or "").strip()
    if not text:
        raise ApiError.rule("EVAL_Q_EMPTY", "问题不能为空")
    q.question = text[:1000]
    q.expect_docs = _clean(body.expect_docs)
    q.expect_projects = _clean(body.expect_projects)
    q.expect_points = _clean(body.expect_points)
    q.expect_ask = bool(body.expect_ask)
    q.dept = (body.dept or "").strip() or None


def list_questions(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    qs = db.scalars(select(EvalQuestion).where(EvalQuestion.company_id == me.company_id, EvalQuestion.is_active.is_(True))
                    .order_by(EvalQuestion.code)).all()
    runs = db.execute(select(EvalRun.id, EvalRun.started_at).where(
        EvalRun.company_id == me.company_id, EvalRun.status == EvalRunStatus.DONE)
        .order_by(EvalRun.started_at.desc()).limit(6)).all()
    order = [rid for rid, _ in sorted(runs, key=lambda r: r[1])]
    results: dict[tuple[uuid.UUID, uuid.UUID], tuple[bool | None, bool | None]] = {}
    if order:
        for rid, qid, r_ok, a_ok in db.execute(select(EvalResult.run_id, EvalResult.question_id, EvalResult.retrieval_ok,
                                                      EvalResult.answer_ok).where(EvalResult.run_id.in_(order))):
            results.setdefault((rid, qid), (r_ok, a_ok))
    return [{
        "id": str(q.id), "code": q.code, "question": q.question, "expectDocs": q.expect_docs or [],
        "expectProjects": q.expect_projects or [], "expectPoints": q.expect_points or [], "expectAsk": q.expect_ask,
        "dept": q.dept, "source": q.source, "issueId": str(q.issue_id) if q.issue_id else None,
        "createdAt": _iso(q.created_at),
        "history": [{"retrievalOk": results[(rid, q.id)][0], "answerOk": results[(rid, q.id)][1]}
                    for rid in order if (rid, q.id) in results],
    } for q in qs]


def add_question(db: Session, me: CurrentUser, body: Any) -> dict[str, Any]:
    q = EvalQuestion(company_id=me.company_id, code=next_code(_codes(db, me)), question="",
                     source="manual" if body.issue_id is None else "issue", issue_id=body.issue_id,
                     created_by_id=me.id, created_at=utcnow())
    _apply(q, body)
    db.add(q)
    db.flush()
    if body.issue_id is not None:
        issue = db.scalar(select(AnswerIssue).where(AnswerIssue.id == body.issue_id,
                                                    AnswerIssue.company_id == me.company_id))
        if issue is not None:
            issue.eval_question_id = q.id
    db.commit()
    return {"id": str(q.id), "code": q.code}


def _question(db: Session, me: CurrentUser, question_id: uuid.UUID) -> EvalQuestion:
    q = db.scalar(select(EvalQuestion).where(EvalQuestion.id == question_id, EvalQuestion.company_id == me.company_id))
    if q is None:
        raise ApiError.not_found("NOT_FOUND", "没有这道题")
    return q


def update_question(db: Session, me: CurrentUser, question_id: uuid.UUID, body: Any) -> None:
    _apply(_question(db, me, question_id), body)
    db.commit()


def remove_question(db: Session, me: CurrentUser, question_id: uuid.UUID) -> None:
    _question(db, me, question_id).is_active = False
    db.commit()


def _str_list(o: dict[str, Any], key: str) -> list[str]:
    v = o.get(key)
    if not isinstance(v, list):
        return []
    return [x.strip() for x in v if isinstance(x, str) and x.strip()][:20]


def import_questions(db: Session, me: CurrentUser, text: str | None) -> dict[str, Any]:
    """批量导入：一行一题的 JSON（q、id、expect_docs、expect_projects、expect_points、expect_ask、dept）；// 开头的行跳过。"""
    lines = [ln.strip() for ln in (text or "").split("\n")]
    lines = [ln for ln in lines if ln and not ln.startswith("//")]
    if len(lines) > 1000:
        raise ApiError.rule("IMPORT_TOO_MANY", "一次最多导入 1000 题")
    codes = _codes(db, me)
    added, errors = 0, []
    for n, line in enumerate(lines, start=1):
        try:
            o = json.loads(line)
        except ValueError:
            errors.append(f"第 {n} 行不是合法的 JSON")
            continue
        q_text = o.get("q").strip() if isinstance(o, dict) and isinstance(o.get("q"), str) else ""
        if not q_text:
            errors.append(f"第 {n} 行没有 q（问题）")
            continue
        code = o.get("id").strip() if isinstance(o.get("id"), str) else ""
        if not code or code in codes:
            code = next_code(codes)
        code = code[:32]
        codes.add(code)
        db.add(EvalQuestion(company_id=me.company_id, code=code, question=q_text,
                            expect_docs=_str_list(o, "expect_docs"), expect_projects=_str_list(o, "expect_projects"),
                            expect_points=_str_list(o, "expect_points"), expect_ask=o.get("expect_ask") is True,
                            dept=o.get("dept") if isinstance(o.get("dept"), str) else None, source="import",
                            created_by_id=me.id, created_at=utcnow()))
        added += 1
    db.commit()
    return {"added": added, "errors": errors[:20]}


# ── 跑一遍 ───────────────────────────────────────────────

def _run_row(r: EvalRun) -> dict[str, Any]:
    return {"id": str(r.id), "status": r.status, "total": r.total, "finished": r.finished,
            "retrievalTotal": r.retrieval_total, "retrievalOk": r.retrieval_ok, "answerTotal": r.answer_total,
            "answerOk": r.answer_ok, "runAs": r.run_as, "changes": r.changes, "error": r.error,
            "startedAt": _iso(r.started_at), "finishedAt": _iso(r.finished_at)}


def list_runs(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    rows = db.scalars(select(EvalRun).where(EvalRun.company_id == me.company_id)
                      .order_by(EvalRun.started_at.desc()).limit(20)).all()
    return [_run_row(r) for r in rows]


def snapshot(db: Session, me: CurrentUser, questions: int) -> dict[str, str]:
    """当时的配置和资料、别名、术语、测试题数量。和上一次比就知道中间改了什么。"""
    from app.modules.documents.enums import ParseStatus
    from app.modules.documents.models import Document

    snap: dict[str, str] = {}
    everything = runtime_config.get_all(db)
    for key, _, count in logic.CONFIG_ITEMS:
        if not count and key in everything:
            snap[key] = str(everything[key]).strip('"')
    snap["count.docs"] = str(int(db.scalar(select(func.count()).select_from(Document).where(
        Document.parse_status == ParseStatus.PARSED, Document.is_withdrawn.is_(False))) or 0))
    snap.update(_vocab_counts(db))
    for fn in _snapshot_counts:
        snap.update({k: str(v) for k, v in (fn(db, me) or {}).items()})
    snap["count.questions"] = str(questions)
    return snap


def _vocab_counts(db: Session) -> dict[str, str]:
    """别名多少个（在用的词表项的别名加起来）、术语多少条（已确认的）。老系统快照里就有这两项。"""
    from app.modules.terms.models import Term, TermStatus
    from app.modules.vocab.match import split_aliases
    from app.modules.vocab.models import VocabTerm

    aliases = db.scalars(select(VocabTerm.aliases).where(VocabTerm.is_active.is_(True),
                                                         VocabTerm.aliases.isnot(None))).all()
    terms = int(db.scalar(select(func.count()).select_from(Term).where(Term.status == TermStatus.APPROVED)) or 0)
    return {"count.aliases": str(sum(len(split_aliases(a)) for a in aliases)), "count.terms": str(terms)}


def start_run(db: Session, me: CurrentUser, level: str | None) -> uuid.UUID:
    if db.scalar(select(EvalRun.id).where(EvalRun.company_id == me.company_id,
                                          EvalRun.status == EvalRunStatus.RUNNING).limit(1)) is not None:
        raise ApiError.rule("EVAL_RUNNING", "上一轮还在跑，等它跑完再来")
    total = int(db.scalar(select(func.count()).select_from(EvalQuestion).where(
        EvalQuestion.company_id == me.company_id, EvalQuestion.is_active.is_(True))) or 0)
    if total == 0:
        raise ApiError.rule("EVAL_EMPTY", "还没有测试题。先从错题里存几题，或者导入一批。")
    run_as = runtime_config.get_str(db, CONFIG_EVAL_USER, "").strip()
    if not run_as:
        run_as = me.username
    elif db.scalar(select(AppUser.id).where(AppUser.username == run_as, AppUser.company_id == me.company_id,
                                            AppUser.is_active.is_(True))) is None:
        raise ApiError.rule("EVAL_USER", f"系统设置里的测试账号「{run_as}」不存在或已停用")
    snap = snapshot(db, me, total)
    snap["eval.level"] = logic.parse_level(level)
    prev = db.scalar(select(EvalRun.config).where(
        EvalRun.company_id == me.company_id, EvalRun.status == EvalRunStatus.DONE, EvalRun.config.is_not(None))
        .order_by(EvalRun.started_at.desc()).limit(1))
    changes = "\n".join(logic.describe_changes(prev if isinstance(prev, dict) else None, snap))
    run = EvalRun(company_id=me.company_id, total=total, run_as=run_as, started_by_id=me.id, started_at=utcnow(),
                  config=snap, changes=changes or None, status=EvalRunStatus.RUNNING)
    db.add(run)
    db.commit()
    write_audit("quality.eval.start", user=me, target_type="eval_run", target_id=run.id,
                detail={"total": total, "runAs": run_as})
    return run.id


def _passed(r: bool | None, a: bool | None) -> bool:
    return r is not False and a is not False


def get_run(db: Session, me: CurrentUser, run_id: uuid.UUID) -> dict[str, Any]:
    run = db.scalar(select(EvalRun).where(EvalRun.id == run_id, EvalRun.company_id == me.company_id))
    if run is None:
        raise ApiError.not_found("NOT_FOUND", "没有这次记录")
    prev_id = db.scalar(select(EvalRun.id).where(
        EvalRun.company_id == me.company_id, EvalRun.status == EvalRunStatus.DONE, EvalRun.started_at < run.started_at)
        .order_by(EvalRun.started_at.desc()).limit(1))
    rows = db.execute(select(EvalResult, EvalQuestion).join(EvalQuestion, EvalQuestion.id == EvalResult.question_id)
                      .where(EvalResult.run_id == run_id).order_by(EvalQuestion.code)).all()
    prev: dict[uuid.UUID, tuple[bool | None, bool | None]] = {}
    if prev_id is not None:
        for qid, r_ok, a_ok in db.execute(select(EvalResult.question_id, EvalResult.retrieval_ok, EvalResult.answer_ok)
                                          .where(EvalResult.run_id == prev_id)):
            prev.setdefault(qid, (r_ok, a_ok))
    from app.modules.quality.evalrun import HIDDEN_ANSWER
    from app.modules.quality.visible import private_docs

    private = private_docs(db, {i for x, _ in rows for i in x.doc_ids or []})
    results = []
    for x, q in rows:
        hidden = any(i in private for i in x.doc_ids or [])          # 跑的时候分享着，后来收回了
        now = _passed(x.retrieval_ok, x.answer_ok)
        if q.id not in prev:
            trend = "new"
        else:
            before = _passed(*prev[q.id])
            trend = "same" if now == before else ("better" if now else "worse")
        results.append({"questionId": str(q.id), "code": q.code, "question": q.question, "dept": q.dept,
                        "retrievalOk": x.retrieval_ok, "answerOk": x.answer_ok, "askOk": x.ask_ok,
                        "missingPoints": x.missing_points or [], "foundDocs": [] if hidden else x.found_docs or [],
                        "answer": HIDDEN_ANSWER if hidden else x.answer,
                        "error": x.error, "seconds": x.seconds, "trend": trend})
    return {**_run_row(run), "previousRunId": str(prev_id) if prev_id else None, "results": results}
