"""请求体。字段对外是 camelCase，和老接口一致。"""
from __future__ import annotations

import uuid

from pydantic import Field

from app.core.schemas import CamelModel


class KbCreateBody(CamelModel):
    name: str | None = None
    tier: str | None = None
    default_chunk_strategy: str | None = None
    description: str | None = None


class KbUpdateBody(CamelModel):
    name: str | None = None
    default_chunk_strategy: str | None = None
    description: str | None = None
    is_active: bool | None = None       # 老接口没有；不给就不动


class DocIdsBody(CamelModel):
    doc_ids: list[uuid.UUID] = Field(default_factory=list)


class RejectBody(CamelModel):
    doc_ids: list[uuid.UUID] = Field(default_factory=list)
    reason: str | None = None


class ShareBody(CamelModel):
    """谁能查：Company（全公司）/ Departments（shareDeptIds 里那几个部门，含它们下面的）。"""

    visibility: str
    share_dept_ids: list[uuid.UUID] = Field(default_factory=list)


class ReparseBody(CamelModel):
    new_strategy: str | None = None


class MetaBatchFilter(CamelModel):
    """批量修正元数据：改哪些。几个条件要同时满足，值要完全一样；空的不算条件。"""

    kb_id: uuid.UUID | None = None
    customer_name: str | None = None
    doc_category: str | None = None
    year: int | None = None
    device_type: str | None = None


class MetaBatchSet(CamelModel):
    """改成什么；空的不改。"""

    customer_name: str | None = None
    device_type: str | None = None
    doc_category: str | None = None
    year: int | None = None
    project_no: str | None = None


class MetaBatchBody(CamelModel):
    filter: MetaBatchFilter
    set: MetaBatchSet


class PublishDraftBody(CamelModel):
    doc_id: uuid.UUID
    # 源文档是「机密」时必须明确写 true 才给发（界面现在不发这一项，所以机密的要另传一份能公开的）
    confirm_confidential: bool = False


class PublishWithdrawBody(CamelModel):
    reason: str | None = None


class RetrieveBody(CamelModel):
    query: str = ""
    kb_ids: list[uuid.UUID] | None = None
    customer_name: str | None = None
    year: int | None = None
    device_type: str | None = None
    doc_category: str | None = None
    allow_below_threshold: bool = False
