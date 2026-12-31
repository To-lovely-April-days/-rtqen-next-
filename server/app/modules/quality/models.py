"""回答质量这块的表。表名、列名沿用老库（answer_issue、eval_question、eval_run、eval_result）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, Float, ForeignKey, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class IssueSource:
    FEEDBACK = "Feedback"          # 员工点了「没帮上」
    NO_EVIDENCE = "NoEvidence"     # 查了资料却一条没用上
    UNVERIFIED = "Unverified"      # 回答里的数字在原文里核对不上
    ALL = ("Feedback", "NoEvidence", "Unverified")


class IssueStatus:
    OPEN = "Open"
    RESOLVED = "Resolved"
    DISMISSED = "Dismissed"


class EvalRunStatus:
    RUNNING = "Running"
    DONE = "Done"
    FAILED = "Failed"


class AnswerIssue(Base):
    """一条「答得不好」的记录：员工点了「没帮上」，或者系统自己发现（查了资料一条没用上、数字核对不上）。
    管理员在「回答质量」里看当时怎么查的、错在哪一步，修完标已处理；提问人要求的话，处理完告诉他。
    一条回答一种来源最多一条（员工改了主意就更新那一条）。"""

    __tablename__ = "answer_issue"
    __table_args__ = (
        Index("ix_answer_issue_company_id_status_created_at", "company_id", "status", "created_at"),
        Index("ix_answer_issue_message_id_source", "message_id", "source", unique=True),
        Index("ix_answer_issue_reporter_id_status", "reporter_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    message_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("qa_message.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(Text)
    # 员工选的「哪里不对」：no_docs / wrong_docs / wrong / incomplete / other。系统发现的为空
    reason: Mapped[str | None] = mapped_column(Text)
    # 员工补的一句：正确的是什么、应该在哪份资料里
    comment: Mapped[str | None] = mapped_column(Text)
    notify: Mapped[bool] = mapped_column(Boolean, default=False)       # 处理完要不要告诉提问人
    reporter_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, default=IssueStatus.OPEN)
    # 管理员判断的「错在哪一步」：missing / parse / alias / crowded / model / not_issue
    category: Mapped[str | None] = mapped_column(Text)
    resolve_note: Mapped[str | None] = mapped_column(Text)             # 处理说明，告诉提问人时用
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime)      # 提问人看过「处理好了」的提示
    eval_question_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class EvalQuestion(Base):
    """测试题：以后每次调整都拿这些题问一遍，看变好还是变差。题目里可能有客户信息，只存在公司服务器上。"""

    __tablename__ = "eval_question"
    __table_args__ = (Index("ix_eval_question_company_id_code", "company_id", "code", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(Text)                             # 题号（Q001…），比较两次结果时靠它对齐
    question: Mapped[str] = mapped_column(Text)
    expect_docs: Mapped[list[str]] = mapped_column(JSONType, default=list)      # 应该查到的资料（文件名或标题里的一段）
    expect_projects: Mapped[list[str]] = mapped_column(JSONType, default=list)
    expect_points: Mapped[list[str]] = mapped_column(JSONType, default=list)    # 答案要点；一条里用 | 隔开 = 任一种说法都算
    expect_ask: Mapped[bool] = mapped_column(Boolean, default=False)            # 这题应该先问清楚再答
    dept: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)                           # issue 从错题存的 / import 批量导入 / manual 手动加
    issue_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class EvalRun(Base):
    """跑一遍测试题。config 记下当时的配置和资料数量，和上一次比就知道中间改了什么。"""

    __tablename__ = "eval_run"
    __table_args__ = (Index("ix_eval_run_company_id_started_at", "company_id", "started_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, default=EvalRunStatus.RUNNING)
    total: Mapped[int] = mapped_column(Integer, default=0)
    finished: Mapped[int] = mapped_column(Integer, default=0)
    retrieval_total: Mapped[int] = mapped_column(Integer, default=0)    # 有「应该查到的资料/项目」的题数
    retrieval_ok: Mapped[int] = mapped_column(Integer, default=0)
    answer_total: Mapped[int] = mapped_column(Integer, default=0)       # 有「答案要点」的题数
    answer_ok: Mapped[int] = mapped_column(Integer, default=0)
    run_as: Mapped[str] = mapped_column(Text)                           # 用哪个账号问的
    config: Mapped[Any | None] = mapped_column(JSONType)                # 当时的配置和计数快照
    changes: Mapped[str | None] = mapped_column(Text)                   # 和上一次比改了什么，一行一项
    error: Mapped[str | None] = mapped_column(Text)
    started_by_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class EvalResult(Base):
    """一题的结果。"""

    __tablename__ = "eval_result"
    __table_args__ = (
        Index("ix_eval_result_question_id", "question_id"),
        Index("ix_eval_result_run_id_question_id", "run_id", "question_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("eval_run.id", ondelete="CASCADE"))
    question_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("eval_question.id", ondelete="CASCADE"))
    retrieval_ok: Mapped[bool | None] = mapped_column(Boolean)          # 应该查到的都查到了；题目没写要查什么时为空
    answer_ok: Mapped[bool | None] = mapped_column(Boolean)             # 要点都说到了（且该问的问了）；没写要点时为空
    ask_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    missing_points: Mapped[list[str]] = mapped_column(JSONType, default=list)
    found_docs: Mapped[list[str]] = mapped_column(JSONType, default=list)
    doc_ids: Mapped[list[str] | None] = mapped_column(JSONType)         # 用到了哪几份资料：后来收回分享的，看的时候不再露名字和回答
    answer: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
