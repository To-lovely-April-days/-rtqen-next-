"""备份运行记录。表名、列名沿用老库（backup_run）。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, new_id, utcnow


class BackupKind:
    LOCAL_INCREMENTAL = "LocalIncremental"   # 只备数据库（按小时）
    LOCAL_FULL = "LocalFull"                 # 数据库 + 上传的原件（按天）
    REMOTE_FULL = "RemoteFull"               # 全量再抄一份到异地目录（按天；没配异地目录就不做）
    ALL = ("LocalIncremental", "LocalFull", "RemoteFull")


class BackupRun(Base):
    """一次备份。失败要告警，不能只写日志；界面显示最近一次的时间、结果和大小。"""

    __tablename__ = "backup_run"
    __table_args__ = (Index("ix_backup_run_kind_started_at", "kind", "started_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    ok: Mapped[bool | None] = mapped_column(Boolean)           # 空 = 还在跑
    size_bytes: Mapped[int | None] = mapped_column(BigInteger().with_variant(Integer, "sqlite"))
    target: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    # 「我已知悉」：只记是谁、什么时候点的，不撤告警
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    acknowledged_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
