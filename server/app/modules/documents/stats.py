"""上传统计的算法（照搬老系统 UploadStats.cs）。状态的分法和文档列表上面那排一致。"""
from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from app.modules.documents.enums import ParseStatus, ReviewStatus


@dataclass(frozen=True)
class UploadGroup:
    """数据库按「上传人 + 审核 + 读的状态」分好组的一行。"""

    user_id: uuid.UUID
    review: str
    parse: str
    count: int
    size: int
    recent: int
    last: datetime


@dataclass(frozen=True)
class UploadTally:
    """一个人（或全部人）传了多少。六种状态加起来正好等于 count。"""

    count: int = 0
    size: int = 0
    done: int = 0
    stored: int = 0
    working: int = 0
    failed: int = 0
    pending: int = 0
    rejected: int = 0
    recent: int = 0
    last: datetime | None = None

    def as_dict(self) -> dict:
        return {"count": self.count, "size": self.size, "done": self.done, "stored": self.stored,
                "working": self.working, "failed": self.failed, "pending": self.pending,
                "rejected": self.rejected, "recent": self.recent, "last": self.last}


def tally(groups: Iterable[UploadGroup]) -> UploadTally:
    count = size = done = stored = working = failed = pending = rejected = recent = 0
    last: datetime | None = None
    for g in groups:
        count += g.count
        size += g.size
        recent += g.recent
        if last is None or g.last > last:
            last = g.last
        # 先看审核：没通过的还没轮到读
        if g.review == ReviewStatus.PENDING:
            pending += g.count
        elif g.review == ReviewStatus.REJECTED:
            rejected += g.count
        elif g.parse == ParseStatus.PARSED:
            done += g.count
        elif g.parse == ParseStatus.STORED_ONLY:
            stored += g.count
        elif g.parse == ParseStatus.FAILED:
            failed += g.count
        else:
            working += g.count
    return UploadTally(count, size, done, stored, working, failed, pending, rejected, recent, last)


def by_user(groups: Iterable[UploadGroup]) -> list[tuple[uuid.UUID, UploadTally]]:
    """每人一行，传得多的在前；一样多的按最近上传排。"""
    per: dict[uuid.UUID, list[UploadGroup]] = {}
    for g in groups:
        per.setdefault(g.user_id, []).append(g)
    rows = [(uid, tally(gs)) for uid, gs in per.items()]
    rows.sort(key=lambda r: (r[1].count, r[1].last.timestamp() if r[1].last else 0.0), reverse=True)
    return rows
