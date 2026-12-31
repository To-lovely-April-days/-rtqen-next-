"""技能的接口。地址、字段照老后端：

- ``/api/skills…``（SkillsController）：后台「技能管理」，要「模板与条款库管理」权限。保存即留一版；
  改过内容的要重新审核才给助手用（启用中的技能保存后变成草稿或待审核）。
- ``/api/skill-store…``（SkillStoreController）：前台「技能库」，按场景分栏列出这个人能用的技能，装上 / 卸载（只管自己）。
- ``GET /api/chat/skills``（ChatController）：聊天页「＋ → 技能」里的清单。

和老系统不一样的：导入开源技能时「让模型先译成中文」那一步没有接（后端手里没有直接调模型的客户端），
勾了也按原文导入，版本说明里写明。
"""
from __future__ import annotations

import io
import uuid
import zipfile
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db, new_id, utcnow
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.accounts.models import AppUser
from app.modules.skills import catalog, files, service
from app.modules.skills.models import AssistantSkill, AssistantSkillVersion, SkillUse

router = APIRouter()

_manage = require_permission("template.manage")
MAX_IMPORT_BYTES = 5 * 1024 * 1024


# ── 后台「技能管理」────────────────────────────────────────

class SkillBody(CamelModel):
    code: str | None = None
    name: str | None = None
    category: str | None = None
    description: str | None = None
    body: str | None = None
    roles: list[str] | None = None
    ref_doc_ids: list[uuid.UUID] | None = None
    submit: bool = False
    note: str | None = None


class StatusBody(CamelModel):
    status: str | None = None


class MenuBody(CamelModel):
    in_menu: bool


def _tool_labels() -> list[dict[str, str]]:
    """技能正文里能提的工具：后端现在登记了的（goose 里叫 steward__<名字>），加上 goose 自带的加载技能。"""
    out = [{"code": "load_skill", "label": "加载技能"}]
    try:
        from app.tools import base

        out += [{"code": files.PREFIX + t.name, "label": t.label} for t in base.TOOLS.values()]
    except Exception:  # noqa: BLE001 工具那块没装上
        pass
    return out


def _find(db: Session, me: CurrentUser, skill_id: uuid.UUID) -> AssistantSkill:
    s = db.get(AssistantSkill, skill_id)
    if s is None or s.company_id != me.company_id:
        raise ApiError.not_found("NOT_FOUND", "没有这个技能")
    return s


def _row(s: AssistantSkill, used: dict[uuid.UUID, tuple[int, int]]) -> dict[str, Any]:
    u = used.get(s.id, (0, 0))
    return {"id": str(s.id), "code": s.code, "name": s.name, "category": s.category, "description": s.description,
            "source": s.source, "status": s.status, "version": s.version, "updatedAt": s.updated_at.isoformat(),
            "roles": list(s.roles or []), "inMenu": s.in_menu, "usedWeek": u[0], "notHelpfulWeek": u[1]}


def _log(action: str, me: CurrentUser, s: AssistantSkill) -> None:
    write_audit(action, user=me, target_type="assistant_skill", target_id=s.id,
                detail={"code": s.code, "version": s.version, "status": s.status})


def _apply(s: AssistantSkill, b: SkillBody) -> None:
    name = (b.name or "").strip()
    if not name:
        raise ApiError.rule("SKILL_NAME", "名称不能为空")
    desc = (b.description or "").strip()
    if not desc:
        raise ApiError.rule("SKILL_DESC", "「什么时候用」不能为空——模型只凭这一句决定要不要翻看")
    body = (b.body or "").strip()
    if len(body) > 20000:
        raise ApiError.rule("SKILL_TOO_LONG", "正文太长了")
    s.name = name[:40]
    s.description = desc[:200]
    s.category = b.category if b.category in service.CATEGORIES else "其他"
    s.body = body
    s.roles = list(dict.fromkeys(r.strip() for r in (b.roles or []) if r and r.strip()))
    s.ref_doc_ids = [str(i) for i in dict.fromkeys(b.ref_doc_ids or [])][:10]


def _snapshot(s: AssistantSkill, me: CurrentUser, note: str | None) -> AssistantSkillVersion:
    note = (note or "").strip()[:200] or None
    return AssistantSkillVersion(skill_id=s.id, version=s.version, name=s.name, description=s.description, body=s.body,
                                 note=note, edited_by_id=me.id, edited_at=utcnow())


def _names(db: Session, ids: list[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    want = list({i for i in ids if i is not None})
    if not want:
        return {}
    return {i: n for i, n in db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(want))).all()}


@router.get("/api/skills/meta")
def meta(me: CurrentUser = Depends(_manage)) -> dict[str, Any]:  # noqa: ARG001
    return {"categories": service.CATEGORIES, "tools": _tool_labels(), "maxBody": files.MAX_BODY,
            "licenses": list(files.OPEN_LICENSES)}


@router.get("/api/skills")
def list_skills(me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    from datetime import timedelta

    from app.modules.chat.models import QaMessage, QaSession

    since = utcnow() - timedelta(days=7)
    skills = db.scalars(select(AssistantSkill).where(AssistantSkill.company_id == me.company_id)
                        .order_by(AssistantSkill.category, AssistantSkill.name)).all()
    used = service.usage(db, me.company_id)
    total = db.scalar(select(func.count()).select_from(QaMessage).join(QaSession, QaMessage.session_id == QaSession.id)
                      .where(QaSession.company_id == me.company_id, QaMessage.at >= since)) or 0
    with_skill = db.scalar(select(func.count(func.distinct(SkillUse.message_id))).where(
        SkillUse.company_id == me.company_id, SkillUse.at >= since)) or 0
    return {"answersWeek": int(total), "answersWithSkillWeek": int(with_skill), "items": [_row(s, used) for s in skills]}


@router.post("/api/skills/import")
def import_skill(file: UploadFile = File(...), dry_run: bool = Form(True, alias="dryRun"),
                 translate: bool = Form(False), category: str | None = Form(None),
                 me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    """导入 SKILL.md 或技能文件夹的 zip。dryRun=true 只做检查；否则存成草稿（来源「改编开源」）。"""
    data = file.file.read(MAX_IMPORT_BYTES + 1)
    if not data:
        raise ApiError.rule("SKILL_FILE", "选一个 SKILL.md 或技能文件夹的 zip")
    if len(data) > MAX_IMPORT_BYTES:
        raise ApiError.rule("SKILL_FILE", "文件超过 5MB，导不了")
    file_name = file.filename or "SKILL.md"
    references: list[str] = []
    scripts: list[str] = []
    if file_name.lower().endswith(".zip"):
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise ApiError.rule("SKILL_FILE", "这个压缩包打不开") from e
        entries = [i for i in z.infolist() if not i.is_dir()]
        mds = sorted((i for i in entries if i.filename.rsplit("/", 1)[-1].lower() == "skill.md"),
                     key=lambda i: len(i.filename))
        if not mds:
            raise ApiError.rule("SKILL_NO_MD", "压缩包里没有 SKILL.md")
        if mds[0].file_size > MAX_IMPORT_BYTES:
            raise ApiError.rule("SKILL_FILE", "SKILL.md 太大了")
        text = files_text(z.read(mds[0]))
        for i in entries:
            if i is mds[0] or i.file_size == 0:
                continue
            base = i.filename.rsplit("/", 1)[-1]
            if "scripts/" in i.filename.lower() or base.endswith((".py", ".sh", ".js")):
                scripts.append(i.filename)
            elif base.lower().endswith(".md"):
                references.append(i.filename)
    else:
        text = files_text(data)
    p = files.parse(text)
    code = files.normalize_code(p.name)
    exists = bool(code) and service.by_code(db, me.company_id, code) is not None
    checks = {"name": p.name, "code": code, "description": p.description, "license": p.license,
              "licenseOk": files.license_ok(p.license), "length": files.length(p.body), "maxBody": files.MAX_BODY,
              "unknownTools": files.unknown_tools(p.body), "scripts": scripts, "references": references,
              "exists": exists}
    if dry_run:
        return {"checks": checks, "saved": None}
    if not checks["licenseOk"]:
        raise ApiError.rule("SKILL_LICENSE", "没有声明可以商用、修改的许可证（如 Apache-2.0、MIT），不能导入")
    if not code:
        raise ApiError.rule("SKILL_CODE", "SKILL.md 里没有 name")
    if exists:
        raise ApiError.rule("SKILL_DUP", f"已经有代号为 {code} 的技能了")
    note = f"从 {file_name} 导入（{p.license}）"
    if translate:
        note += "，没有翻译（让模型先译成中文这一步还没接上），保留原文"
    now = utcnow()
    title = (p.meta.get("title") or p.name)[:40]
    s = AssistantSkill(id=new_id(), company_id=me.company_id, code=code, name=title,
                       category=category if category in service.CATEGORIES else "其他",
                       description=p.description[:200], body=p.body, source="adapted", license=p.license,
                       status="Draft", version=1, created_at=now, updated_at=now, updated_by_id=me.id,
                       roles=[], ref_doc_ids=[], in_menu=True)
    db.add(s)
    db.add(_snapshot(s, me, note))
    db.commit()
    _log("skill.import", me, s)
    return {"checks": checks, "saved": str(s.id)}


def files_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


@router.get("/api/skills/{skill_id:uuid}")
def get_skill(skill_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _find(db, me, skill_id)
    versions = db.scalars(select(AssistantSkillVersion).where(AssistantSkillVersion.skill_id == skill_id)
                          .order_by(AssistantSkillVersion.version.desc()).limit(30)).all()
    people = _names(db, [*[v.edited_by_id for v in versions], s.reviewed_by_id])
    docs: list[dict[str, str]] = []
    ref_ids = []
    for raw in s.ref_doc_ids or []:
        try:
            ref_ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if ref_ids:
        from app.modules.documents.access import not_private_to_others
        from app.modules.documents.models import Document

        docs = [{"id": str(i), "title": t} for i, t in
                db.execute(select(Document.id, Document.title).where(
                    Document.id.in_(ref_ids), not_private_to_others(me.id))).all()]
    used = service.usage(db, me.company_id, only=skill_id)
    return {**_row(s, used), "body": s.body, "license": s.license,
            "reviewedAt": s.reviewed_at.isoformat() if s.reviewed_at else None,
            "reviewer": people.get(s.reviewed_by_id) if s.reviewed_by_id else None, "refDocs": docs,
            "length": files.length(s.body), "unknownTools": files.unknown_tools(s.body),
            "versions": [{"version": v.version, "note": v.note, "editedAt": v.edited_at.isoformat(),
                          "editor": people.get(v.edited_by_id) if v.edited_by_id else None} for v in versions]}


@router.post("/api/skills")
def create_skill(body: SkillBody, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, str]:
    code = files.normalize_code(body.code)
    if not code:
        raise ApiError.rule("SKILL_CODE", "代号要用英文字母、数字和连字符，比如 material-selection")
    if code in service.SHADOWED:
        raise ApiError.rule("SKILL_CODE", f"{code} 这个代号留给系统用了，换一个")
    if service.by_code(db, me.company_id, code) is not None:
        raise ApiError.rule("SKILL_DUP", f"已经有代号为 {code} 的技能了")
    now = utcnow()
    s = AssistantSkill(id=new_id(), company_id=me.company_id, code=code, name="", category="", description="",
                       status="Review" if body.submit else "Draft", version=1, created_at=now, updated_at=now,
                       updated_by_id=me.id, source="own", in_menu=True, roles=[], ref_doc_ids=[])
    _apply(s, body)
    db.add(s)
    db.add(_snapshot(s, me, body.note or "新建"))
    db.commit()
    _log("skill.create", me, s)
    return {"id": str(s.id)}


@router.put("/api/skills/{skill_id:uuid}")
def update_skill(skill_id: uuid.UUID, body: SkillBody, me: CurrentUser = Depends(_manage),
                 db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _find(db, me, skill_id)
    changed = (s.name != (body.name or "").strip() or s.description != (body.description or "").strip()
               or s.body != (body.body or "").strip())
    _apply(s, body)
    s.updated_at, s.updated_by_id = utcnow(), me.id
    if changed:
        s.version += 1
        db.add(_snapshot(s, me, body.note))
        s.status = "Review" if body.submit else "Draft"          # 改了内容就要重新审核才给助手用
    elif body.submit and s.status == "Draft":
        s.status = "Review"
    db.commit()
    _log("skill.update", me, s)
    return {"version": s.version, "status": s.status}


@router.post("/api/skills/{skill_id:uuid}/status", status_code=204)
def set_status(skill_id: uuid.UUID, body: StatusBody, me: CurrentUser = Depends(_manage),
               db: Session = Depends(get_db)) -> Response:
    """草稿 / 送审 / 启用（启用 = 审核通过，记下审核人）。"""
    s = _find(db, me, skill_id)
    status = service.STATUSES.get((body.status or "").strip().lower(), s.status)
    if status == "Enabled":
        if not s.body.strip() or "[待写]" in s.body:
            raise ApiError.rule("SKILL_EMPTY", "正文还有「待写」的地方，写完再启用")
        if files.length(s.body) > files.MAX_BODY:
            raise ApiError.rule("SKILL_LONG", f"正文超过 {files.MAX_BODY} 字，本地模型看不完，压短再启用")
        s.reviewed_by_id, s.reviewed_at = me.id, utcnow()
    s.status = status
    db.commit()
    _log("skill.status", me, s)
    return Response(status_code=204)


@router.post("/api/skills/{skill_id:uuid}/menu", status_code=204)
def set_menu(skill_id: uuid.UUID, body: MenuBody, me: CurrentUser = Depends(_manage),
             db: Session = Depends(get_db)) -> Response:
    """出不出现在聊天「用技能」清单里。只是清单显示，不动内容、不用重新审核。"""
    s = _find(db, me, skill_id)
    s.in_menu = body.in_menu
    db.commit()
    _log("skill.menu", me, s)
    return Response(status_code=204)


@router.get("/api/skills/{skill_id:uuid}/versions/{v}")
def version(skill_id: uuid.UUID, v: int, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    _find(db, me, skill_id)
    row = db.scalar(select(AssistantSkillVersion).where(AssistantSkillVersion.skill_id == skill_id,
                                                        AssistantSkillVersion.version == v))
    if row is None:
        raise ApiError.not_found("NOT_FOUND", "没有这一版")
    return {"version": row.version, "name": row.name, "description": row.description, "body": row.body,
            "note": row.note, "editedAt": row.edited_at.isoformat()}


@router.post("/api/skills/{skill_id:uuid}/restore/{v}")
def restore(skill_id: uuid.UUID, v: int, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, int]:
    """退回到某一版：把那一版的内容存成新的一版（待审核）。"""
    s = _find(db, me, skill_id)
    row = db.scalar(select(AssistantSkillVersion).where(AssistantSkillVersion.skill_id == skill_id,
                                                        AssistantSkillVersion.version == v))
    if row is None:
        raise ApiError.not_found("NOT_FOUND", "没有这一版")
    s.name, s.description, s.body = row.name, row.description, row.body
    s.version += 1
    s.status, s.updated_at, s.updated_by_id = "Review", utcnow(), me.id
    db.add(_snapshot(s, me, f"退回到 v{v}"))
    db.commit()
    _log("skill.restore", me, s)
    return {"version": s.version}


@router.delete("/api/skills/{skill_id:uuid}", status_code=204)
def delete_skill(skill_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> Response:
    s = _find(db, me, skill_id)
    code, ver, status = s.code, s.version, s.status
    db.delete(s)
    db.commit()
    write_audit("skill.delete", user=me, target_type="assistant_skill", target_id=skill_id,
                detail={"code": code, "version": ver, "status": status})
    return Response(status_code=204)


def _strip_title(body: str, name: str) -> str:
    b = body.lstrip()
    return b[len(name) + 2:].lstrip() if b.startswith(f"# {name}") else b


@router.get("/api/skills/{skill_id:uuid}/export")
def export(skill_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> Response:
    """导出成 SKILL.md（开放标准格式），能带到别的平台用。"""
    s = _find(db, me, skill_id)
    text = files.write(s.code, s.description, f"# {s.name}\n\n" + _strip_title(s.body, s.name), s.license)
    return Response(content=text.encode("utf-8"), media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{s.code}-SKILL.md"'})


# ── 聊天页「＋ → 技能」────────────────────────────────────────

@router.get("/api/chat/skills")
def chat_skills(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """已启用、放进清单的、这个人的角色能用的、本人没卸载的技能，按分类。
    ppt：技能里用到「做 PPT」，选了它就顺手请用户挑模板（可以不挑）。"""
    return [{"code": s.code, "name": s.name, "category": s.category, "description": s.description,
             "ppt": "make_ppt" in (s.body or "")}
            for s in service.visible_for(db, me) if s.in_menu]


# ── 前台「技能库」──────────────────────────────────────────

def _store_skills(db: Session, me: CurrentUser) -> list[AssistantSkill]:
    return [s for s in service.enabled_for(db, me) if s.category not in catalog.NOT_IN_STORE]


def _icon(s: AssistantSkill, e: catalog.Entry) -> str | None:
    return e.icon or (s.code if e.blurb is not None else None)


@router.get("/api/skill-store")
def store_list(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """技能库的卡片：栏目、名字、卡片上那句话、图、装没装、能不能在「＋」里点着用。"""
    off = set(service.skills_off(db, me))
    rows = sorted(_store_skills(db, me), key=lambda s: (catalog.order_of(s.code), s.name))
    out = []
    for s in rows:
        e = catalog.entry_of(s.code)
        out.append({"code": s.code, "name": s.name, "category": e.cat, "blurb": e.blurb or s.description,
                    "icon": _icon(s, e), "installed": s.code not in off, "usable": s.in_menu})
    return {"categories": catalog.CATS, "skills": out}


def _store_one(db: Session, me: CurrentUser, code: str) -> AssistantSkill:
    s = next((x for x in _store_skills(db, me) if x.code == code), None)
    if s is None:
        raise ApiError.not_found("NOT_FOUND", "没有这个技能")
    return s


@router.get("/api/skill-store/{code}")
def store_detail(code: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """详情（弹窗）：技能描述、示例的问和答。"""
    s = _store_one(db, me, code)
    e = catalog.entry_of(s.code)
    return {"code": s.code, "name": s.name, "category": e.cat, "icon": _icon(s, e),
            "detail": e.detail or e.blurb or s.description, "exampleIn": e.example_in, "exampleOut": e.example_out,
            "installed": s.code not in service.skills_off(db, me), "usable": s.in_menu}


@router.put("/api/skill-store/{code}/install")
def install(code: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """装上（从自己的卸载名单里拿掉）。"""
    _store_one(db, me, code)
    service.set_installed(db, me, code, True)
    return {"code": code, "installed": True}


@router.delete("/api/skill-store/{code}/install")
def uninstall(code: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """卸载：只管自己。"""
    _store_one(db, me, code)
    service.set_installed(db, me, code, False)
    return {"code": code, "installed": False}


# ── 接到对话那块上 ─────────────────────────────────────────

def wire() -> None:
    """每一问之前把技能和规矩写进对话的工作文件夹；点名的技能告诉模型先加载；答完记下用了哪些技能。反复调没关系。"""
    from app.goose import translate
    from app.modules.chat import service as chat

    chat.register_workdir_prep(service.prepare_workdir)
    chat.register_prompt_context(service.prompt_context)
    chat.register_answer_listener(service.on_answer)
    translate.register_tool_labels({"load_skill": "加载技能", "load": "加载技能"})


def on_startup(app: Any) -> None:  # noqa: ARG001
    wire()
