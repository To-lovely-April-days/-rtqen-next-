"""资料这块的表。表名、列名沿用老库；分块、向量、图片那几张表不要了（知识库那边管）。

比老库多的列（都是记知识库那边的编号和状态用的）：
- knowledge_base.kb_dataset_id
- document.kb_dataset_id / kb_doc_id / kb_enabled / chunk_count
另外多一列 document.withdrawn_before_trash：进「最近删除」之前是不是已经下架了。
"""
from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import BigInteger, Boolean, Date, ForeignKey, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base, UtcDateTime, new_id, utcnow
from app.modules.accounts.permissions import Classification
from app.modules.documents.enums import ChunkStrategy, DocVisibility, JobStatus, ParseStatus, ReviewStatus


class KnowledgeBase(Base):
    """资料库。tier 建好后不能改；共享库属集团（没有公司），私有库和公开库属本公司。"""

    __tablename__ = "knowledge_base"
    __table_args__ = (Index("ix_knowledge_base_tier_company_id", "tier", "company_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(Text)
    tier: Mapped[str] = mapped_column(Text)                         # Shared / Private / Public
    company_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("company.id"), nullable=True)
    default_chunk_strategy: Mapped[str] = mapped_column(Text, default=ChunkStrategy.GENERAL)
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    # 知识库那边对应的库编号（第一次往里放文件时建）
    kb_dataset_id: Mapped[str | None] = mapped_column(Text)


class Document(Base):
    """一份文件。密级定谁能看；审核通过、读完、没下架的才查得到。"""

    __tablename__ = "document"
    __table_args__ = (
        Index("ix_document_kb_id_classification_parse_status", "kb_id", "classification", "parse_status"),
        Index("ix_document_review_uploaded_at", "review", "uploaded_at"),
        Index("ix_document_uploaded_by_id", "uploaded_by_id"),
        Index("ix_document_in_drive_uploaded_by_id_folder_id", "in_drive", "uploaded_by_id", "folder_id"),
        Index("ix_document_kb_doc_id", "kb_doc_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    kb_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("knowledge_base.id"))
    file_name: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    file_key: Mapped[str] = mapped_column(Text)                     # 原件存在哪（storage.py 的键）
    file_size: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), default=0)
    content_type: Mapped[str] = mapped_column(Text, default="application/octet-stream")
    sha256: Mapped[str | None] = mapped_column(Text)
    classification: Mapped[str] = mapped_column(Text, default=Classification.INTERNAL)
    parse_status: Mapped[str] = mapped_column(Text, default=ParseStatus.NOT_PARSED)
    parse_error: Mapped[str | None] = mapped_column(Text)
    chunk_strategy_override: Mapped[str | None] = mapped_column(Text)
    parse_version: Mapped[int] = mapped_column(Integer, default=0)
    is_withdrawn: Mapped[bool] = mapped_column(Boolean, default=False)   # 下架：谁也查不到、打不开
    uploaded_by_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    uploaded_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    review: Mapped[str] = mapped_column(Text, default=ReviewStatus.APPROVED)
    review_note: Mapped[str | None] = mapped_column(Text)           # 驳回原因，上传人看得到
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    parsed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    # ── 资料夹（员工自己管的文件）──
    in_drive: Mapped[bool] = mapped_column(Boolean, default=False)
    folder_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    visibility: Mapped[str] = mapped_column(Text, default=DocVisibility.COMPANY)
    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)      # 进了「最近删除」，30 天后彻底删
    # 进「最近删除」之前就已经被资料管理员下架了：找回时照样下架着
    withdrawn_before_trash: Mapped[bool] = mapped_column(Boolean, default=False)
    replaces_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)           # 这是哪份文件的新版本
    version: Mapped[int] = mapped_column(Integer, default=1)
    superseded_at: Mapped[datetime | None] = mapped_column(UtcDateTime)   # 被新版本换下来的时间
    scope_changed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    # ── 知识库那边（新加的列）──
    kb_dataset_id: Mapped[str | None] = mapped_column(Text)        # 放在知识库的哪个库里
    kb_doc_id: Mapped[str | None] = mapped_column(Text)            # 知识库那边的文件编号
    kb_enabled: Mapped[bool] = mapped_column(Boolean, default=False)   # 知识库那边现在是不是开着（查得到）
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)

    kb: Mapped[KnowledgeBase] = relationship(KnowledgeBase, lazy="joined")

    @property
    def is_virtual(self) -> bool:
        return (self.file_key or "").startswith("virtual:")


class DocMetadata(Base):
    """老系统上传时填的那张信息表。新系统上传不再填，这张表留着放从老库导过来的数据。"""

    __tablename__ = "doc_metadata"
    __table_args__ = (
        Index("ix_doc_metadata_project_no", "project_no"),
        Index("ix_doc_metadata_customer_name", "customer_name"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("document.id", ondelete="CASCADE"), primary_key=True)
    project_no: Mapped[str | None] = mapped_column(Text)
    customer_name: Mapped[str] = mapped_column(Text)
    year: Mapped[int] = mapped_column(Integer)
    device_type: Mapped[str] = mapped_column(Text)
    doc_category: Mapped[str] = mapped_column(Text)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    doc_version: Mapped[str | None] = mapped_column(Text)
    effective_date: Mapped[date | None] = mapped_column(Date)


class DocumentKb(Base):
    """一份文件同时放进的别的库（主库记在 document.kb_id 上）。只存一份、只读一次。"""

    __tablename__ = "document_kb"
    __table_args__ = (Index("ix_document_kb_kb_id", "kb_id"),)

    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("document.id", ondelete="CASCADE"), primary_key=True)
    kb_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)


class DocShare(Base):
    """分享给了哪些部门（可见范围是「指定部门」时）。分享给上级部门就含它下面所有部门。"""

    __tablename__ = "doc_share"
    __table_args__ = (Index("ix_doc_share_department_id", "department_id"),)

    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("document.id", ondelete="CASCADE"), primary_key=True)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)


class ParseJob(Base):
    """送去知识库读的记录：什么时候送的、试了几次、现在怎样、没成功是为什么。"""

    __tablename__ = "parse_job"
    __table_args__ = (Index("ix_parse_job_status_queued_at", "status", "queued_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    doc_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("document.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(Text, default="Parse")
    chunk_id: Mapped[int | None] = mapped_column(BigInteger().with_variant(Integer, "sqlite"))   # 老库有，现在不用
    status: Mapped[str] = mapped_column(Text, default=JobStatus.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # 送到了、读的时候因为模型连不上而没读成的次数。和 attempts（送了几次）分开数
    read_failures: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(Text)
    queued_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    queued_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class KbRemoval(Base):
    """该从知识库里删、当时没删掉的（知识库连不上、正在读停不下来）。后台接着删，删掉了这一行就没了。"""

    __tablename__ = "kb_removal"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    dataset_id: Mapped[str] = mapped_column(Text)
    kb_doc_id: Mapped[str] = mapped_column(Text)
    tried_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class PublishRecord(Base):
    """发布到公开库的记录：发布是复制一份，记下谁发的、发的是哪份；撤回要写原因。"""

    __tablename__ = "publish_record"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    source_doc_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    public_doc_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    operator_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    snapshot_key: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    confirmed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    withdrawn_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    withdraw_reason: Mapped[str | None] = mapped_column(Text)
    withdrawn_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
