"""请求体。字段对外是 camelCase，和老接口（DriveController）一致。"""
from __future__ import annotations

import uuid

from app.core.schemas import CamelModel


class FolderBody(CamelModel):
    name: str | None = None
    parent_id: uuid.UUID | None = None


class FolderPatch(CamelModel):
    name: str | None = None
    parent_id: uuid.UUID | None = None
    to_root: bool = False


class DriveFilePatch(CamelModel):
    """改文件：改名、挪文件夹（toRoot = 挪到最外层）、改资料类型和客户、改分享范围（立刻生效）。"""

    name: str | None = None
    folder_id: uuid.UUID | None = None
    to_root: bool = False
    doc_category: str | None = None
    customer_name: str | None = None
    visibility: str | None = None
    share_dept_ids: list[uuid.UUID] | None = None
