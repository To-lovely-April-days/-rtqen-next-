"""故障案例接口收的内容（字段名对外是 camelCase，和老接口一样）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import field_validator

from app.core.schemas import CamelModel


class CaseEdit(CamelModel):
    """录入表单：七个固定栏 + 可以另外加的栏（extra）。必填的在 service 里查，为的是报出老系统那句话。"""

    device_model: str | None = None
    phenomenon: str | None = None
    alarm_code: str | None = None
    cause_analysis: str | None = None
    steps: str | None = None
    spare_parts: str | None = None
    result: str | None = None
    extra: dict[str, str] | None = None

    @field_validator("extra", mode="before")
    @classmethod
    def _extra_as_text(cls, v: Any) -> Any:
        # 另外加的栏一律当文字存；数字、布尔写进来也收
        if isinstance(v, dict):
            return {str(k): "" if x is None else (x if isinstance(x, str) else str(x)) for k, x in v.items()}
        return v


class CaseSearchRequest(CamelModel):
    device_model: str | None = None
    alarm_code: str | None = None
    keyword: str | None = None
    sync_status: str | None = None
    limit: int = 100


class SubmitBody(CamelModel):
    acknowledged: bool = False


class SubmittedCase(CamelModel):
    """公司那一套交给总部的一条案例（走两套之间的通道，不是人填的）。"""

    case_id: UUID
    case_no: str
    source_company: str
    submitter_name: str = ""
    device_model: str
    alarm_code: str | None = None
    phenomenon: str
    cause_analysis: str
    steps: str
    spare_parts: str | None = None
    result: str
    extra: Any = None            # 老系统发的是一段 JSON 文字，这里文字和对象都认
    created_at: datetime


class ApproveBody(CamelModel):
    edited: CaseEdit | None = None


class RejectBody(CamelModel):
    reason: str | None = None
