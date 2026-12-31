"""对话项目的接口（照老后端 ChatProjectsController）。路由不用 /api/projects——那是台账。"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, Response, UploadFile
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.core.schemas import CamelModel
from app.modules.attachments import service as attachments
from app.modules.chat_projects import service

router = APIRouter(prefix="/api/chat-projects")


class EditBody(CamelModel):
    name: str | None = None
    description: str | None = None
    ledger_no: str | None = None


class RenameBody(CamelModel):
    name: str | None = None


@router.get("")
def list_projects(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    return service.list_mine(db, me)


@router.post("")
def create(body: EditBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, str]:
    return {"id": str(service.create(db, me, body.name, body.description, body.ledger_no).id)}


@router.get("/{project_id:uuid}")
def get(project_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    return service.detail(db, me, project_id)


@router.put("/{project_id:uuid}", status_code=204)
def update(project_id: uuid.UUID, body: EditBody, me: CurrentUser = Depends(current_user),
           db: Session = Depends(get_db)) -> Response:
    service.edit(db, me, project_id, body.name, body.description, body.ledger_no)
    return Response(status_code=204)


@router.delete("/{project_id:uuid}", status_code=204)
def archive(project_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    service.archive(db, me, project_id)
    return Response(status_code=204)


@router.post("/{project_id:uuid}/files")
def upload(project_id: uuid.UUID, file: UploadFile = File(...), me: CurrentUser = Depends(current_user),
           db: Session = Depends(get_db)) -> dict[str, Any]:
    return attachments.view(service.add_file(db, me, project_id, file.filename, file.content_type, file.file))


@router.delete("/{project_id:uuid}/files/{file_id:uuid}", status_code=204)
def delete_file(project_id: uuid.UUID, file_id: uuid.UUID, me: CurrentUser = Depends(current_user),
                db: Session = Depends(get_db)) -> Response:
    service.delete_file(db, me, project_id, file_id)
    return Response(status_code=204)


@router.patch("/{project_id:uuid}/files/{file_id:uuid}", status_code=204)
def rename_file(project_id: uuid.UUID, file_id: uuid.UUID, body: RenameBody, me: CurrentUser = Depends(current_user),
                db: Session = Depends(get_db)) -> Response:
    service.rename_file(db, me, project_id, file_id, body.name)
    return Response(status_code=204)


@router.post("/{project_id:uuid}/files/from-drive/{doc_id:uuid}")
def from_drive(project_id: uuid.UUID, doc_id: uuid.UUID, me: CurrentUser = Depends(current_user),
               db: Session = Depends(get_db)) -> dict[str, Any]:
    return attachments.view(service.copy_from_drive(db, me, project_id, doc_id))


@router.post("/{project_id:uuid}/files/from-made/{made_id:uuid}")
def from_made(project_id: uuid.UUID, made_id: uuid.UUID, me: CurrentUser = Depends(current_user),
              db: Session = Depends(get_db)) -> dict[str, Any]:
    return attachments.view(service.copy_from_made(db, me, project_id, made_id))


def wire() -> None:
    """接到对话那块上：归项目时核对是不是本人的；在项目里提问带上项目说明和资料。反复调没关系。"""
    from app.modules.chat import service as chat

    chat.register_project_check(service.usable)
    chat.register_prompt_context(service.prompt_context)


def on_startup(app: Any) -> None:  # noqa: ARG001
    wire()
