"""项目台账的接口（老系统 ProjectsController），外加把文件挂到项目上的两个新接口。"""
from __future__ import annotations

import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.projects import service
from app.modules.projects.service import ProjectEdit, ProjectSearch

router = APIRouter(prefix="/api/projects", tags=["projects"])


class SearchBody(CamelModel):
    customer_name: str | None = None
    year_from: int | None = None
    year_to: int | None = None
    device_type: str | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    delivery_status: str | None = None
    keyword: str | None = None
    limit: int = 200
    location_hint: str | None = None
    project_nos: list[str] | None = None


class EditBody(CamelModel):
    project_no: str | None = None
    customer_name: str | None = None
    year: int | None = None
    device_type: str | None = None
    device_model: str | None = None
    spec_params: str | None = None
    contract_amount: Decimal | None = None
    delivery_status: str | None = None
    owner_id: uuid.UUID | None = None
    doc_path: str | None = None

    def to_edit(self) -> ProjectEdit:
        return ProjectEdit(**self.model_dump())


class LinkBody(CamelModel):
    project_no: str
    doc_ids: list[uuid.UUID]


@router.post("/search")
def search(body: SearchBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """整张台账：只给后台维护台账、管理资料的人。前台不摆项目列表，业务角色在对话里按条件查。
    金额列按角色裁剪，返回里的 amountVisible 告诉界面要不要画这一列。"""
    if not service.can_list_all(me):
        raise ApiError.forbidden("FORBIDDEN", "整张项目台账只在管理后台里看；要查某个客户、某类设备做过的项目，在对话里问。")
    status = None
    if (body.delivery_status or "").strip():
        status = service.parse_status(body.delivery_status)
        if status is None:
            raise ApiError.rule("DELIVERY_STATUS_INVALID", f"交付状态「{body.delivery_status}」不认识")
    return service.search(db, me, ProjectSearch(
        customer_name=body.customer_name, year_from=body.year_from, year_to=body.year_to, device_type=body.device_type,
        amount_min=body.amount_min, amount_max=body.amount_max, delivery_status=status, keyword=body.keyword,
        limit=body.limit, location_hint=body.location_hint, project_nos=body.project_nos))


# 下面两个写在 /{project_no} 前面
@router.post("/link-documents")
def link_documents(body: LinkBody, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
                   db: Session = Depends(get_db)):
    """把几份文件挂到一个项目上（项目详情里列出来）。上传时不再填项目编号，改在这里手工挂。"""
    return {"linked": service.link_documents(db, me, body.project_no, body.doc_ids)}


@router.post("/unlink-documents")
def unlink_documents(body: LinkBody, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
                     db: Session = Depends(get_db)):
    return {"unlinked": service.unlink_documents(db, me, body.project_no, body.doc_ids)}


@router.post("", status_code=204)
def create(body: EditBody, me: CurrentUser = Depends(require_permission(P.META_MANAGE)), db: Session = Depends(get_db)):
    service.create(db, me, body.to_edit())
    return Response(status_code=204)


# 项目编号里可能有「/」，所以用 :path 收
@router.get("/{project_no:path}")
def get(project_no: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """项目详情 + 挂在它下面的文件。"""
    if not service.can_read(me):
        raise ApiError.forbidden("FORBIDDEN", "你的角色不能查询项目台账。")
    detail = service.get(db, me, project_no)
    if detail is None:
        raise ApiError.not_found("NOT_FOUND", "台账里没有这个项目")
    return detail


@router.put("/{project_no:path}", status_code=204)
def update(project_no: str, body: EditBody, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
           db: Session = Depends(get_db)):
    service.update(db, me, project_no, body.to_edit())
    return Response(status_code=204)


# ═══ 启停 ═════════════════════════════════════════════════

def wire() -> None:
    """把台账接到别的块上，能反复调：
    - 台账里的客户名、项目编号登记成「出外网前要隐去的词」（工具那块）；
    - 对话项目关联台账项目号时来这里查（对话项目那块）；
    - 首页「今天的正事」里「我负责的项目有变动」（首页那块）。
    哪一块没装就不登记那一样。"""
    try:
        from app.tools.outbound import register_sensitive_terms
    except ImportError:
        pass
    else:
        register_sensitive_terms(service.sensitive_terms)
    try:
        from app.modules.chat_projects import service as chat_projects
    except ImportError:
        pass
    else:
        chat_projects.register_ledger_lookup(service.ledger_lookup)
    try:
        from app.modules.home import service as home
    except ImportError:
        pass
    else:
        home.register_candidates(service.home_candidates)


def on_startup(app) -> None:  # noqa: ANN001
    wire()
