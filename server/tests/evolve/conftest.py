"""自我改进的测试：假模型（一个假 goose 既答「找原因」也答测试题）、直接摆错题、手动推着后台走。"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core import db as core_db
from app.modules.chat.models import QaMessage, QaSession
from app.modules.evolve import overlay, worker
from app.modules.evolve.models import Improvement
from app.modules.quality.models import AnswerIssue, EvalQuestion
from tests.goose.conftest import fake_services, live  # noqa: F401
from tests.lit_tasks.fakes import model  # noqa: F401


@pytest.fixture(autouse=True)
def _clean(app):
    from app.modules.chat.turns import manager

    overlay.wire()
    worker.reset()
    manager.runs.clear()
    yield
    worker.reset()
    manager.runs.clear()


@pytest.fixture()
def data(app):
    """摆数据、看数据的几个小动作。"""

    def issue(user, question="哈氏的耐温是多少", *, answer="没有查到。", source="Feedback", **cols) -> uuid.UUID:
        with core_db.session_scope() as s:
            sess = QaSession(user_id=user.id, company_id=user.company_id, title=question)
            s.add(sess)
            s.flush()
            m = QaMessage(session_id=sess.id, question=question, answer=answer, payload=cols.pop("payload", None))
            s.add(m)
            s.flush()
            cols.setdefault("reporter_id", user.id if source == "Feedback" else None)
            i = AnswerIssue(company_id=user.company_id, message_id=m.id, source=source, **cols)
            s.add(i)
            s.flush()
            return i.id

    def improvement(company_id, kind="alias", change=None, **cols) -> str:
        with core_db.session_scope() as s:
            n = len(s.scalars(select(Improvement.id)).all()) + 1
            cols.setdefault("status", "Ready")
            i = Improvement(company_id=company_id, code=f"E-{n:03d}", type=kind, title=cols.pop("title", "改"),
                            change=change or {"value": "哈氏合金 C276", "aliases": ["哈氏"]}, **cols)
            s.add(i)
            s.flush()
            return str(i.id)

    def question(company_id, code, text, **cols) -> None:
        with core_db.session_scope() as s:
            s.add(EvalQuestion(company_id=company_id, code=code, question=text, source="manual",
                               created_by_id=uuid.uuid4(), **cols))

    def drain(limit=20) -> int:
        """推着后台把排着的都做完，返回做了几件。"""
        async def go():
            n = 0
            while n < limit and await worker.tick():
                n += 1
            return n
        return asyncio.run(go())

    return SimpleNamespace(issue=issue, improvement=improvement, question=question, drain=drain)
