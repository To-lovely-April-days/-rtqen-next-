"""操作记录：``write_audit(...)``。单独开一个连接写、马上提交，业务那边回滚也不丢。

注意：调它之前，业务会话里要么还没写过东西，要么已经 ``db.commit()`` 了。
PostgreSQL 上随便；SQLite（测试）同一时刻只让一个连接写，业务会话里有没提交的写，这里就写不进去。
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.db import new_session, utcnow

if TYPE_CHECKING:
    from app.core.deps import CurrentUser

log = logging.getLogger("rtqen.audit")


def write_audit(
    action: str,
    result: str = "Success",
    *,
    user: "CurrentUser | None" = None,
    user_id: uuid.UUID | None = None,
    username: str | None = None,
    company_id: uuid.UUID | None = None,
    target_type: str | None = None,
    target_id: Any = None,
    detail: Any = None,
    ip: str | None = None,
    terminal_id: str | None = None,
) -> None:
    """记一条操作记录。

    - ``action``：操作键，如 ``auth.login``、``doc.upload``、``authz.denied``
    - ``result``：``Success`` / ``Denied`` / ``Failed``
    - ``user``：传了就从里面取 是谁、哪个公司、IP、终端号；单独传的同名参数优先
    - ``detail``：字典，存成 JSON
    """
    from app.modules.accounts.models import AuditLog

    if user is not None:
        user_id = user_id or user.id
        username = username or user.username
        company_id = company_id or user.company_id
        ip = ip or user.ip
        terminal_id = terminal_id or user.terminal_id
    row = AuditLog(
        at=utcnow(), user_id=user_id, username=username or "-", company_id=company_id,
        action=action, target_type=target_type,
        target_id=None if target_id is None else str(target_id),
        detail=detail, result=result, ip=ip, terminal_id=terminal_id,
    )
    db = new_session()
    try:
        db.add(row)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        if settings.audit_strict:
            raise
        log.exception("操作记录没写进去：%s %s", action, username)
    finally:
        db.close()
