"""PPT 模板库（照搬老系统 PptTemplateService.cs / PptPages.cs 里管模板的那部分）。

- 导入系统自带的（``ppt.template_dir`` 目录里 templates.json 登记的那些、三套自带主题、「自由设计」）和管理员上传的；
- 在沙箱里分析每页是什么类型（htppt.analyze）；自带主题没有模板文件，在沙箱里做一份样页当「模板文件」；
- 在 office 容器里转每页的缩略图。

套模板做 PPT 在 ``app/tools/ppt.py``；它要的模板清单由 ``usable()`` 给。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import utcnow
from app.modules.documents.storage import FileStorage, get_storage
from app.modules.ppt_templates.models import PptTemplate
from app.modules.webpanel.common import releasing
from app.tools import ppt, services

log = logging.getLogger("rtqen.ppt_templates")

CONFIG_BLOCKED = "ppt.blocked_sources"
# 只许自己下载了用、不许放进共享模板库的网站
DEFAULT_BLOCKED = "slidesgo.com,slidesmania.com,officeplus.cn,create.microsoft.com,templates.office.com,freepik.com,canva.com"
LICENSES = ["CC BY 4.0", "CC BY-SA 4.0", "CC0", "MIT", "Apache-2.0", "公司自有"]
runtime_config.register_defaults({CONFIG_BLOCKED: DEFAULT_BLOCKED})

PREVIEW_WIDTH = 480
PREVIEW_PAGES = 40
OWN = "公司自有"
DESIGN_SLUG = ppt.THEME_PREFIX + "design"
# 改了沙箱里样页的样子（htslides.sample / htdeck.sample）就把对应的加一，下次导入会重做缩略图
DESIGN_VERSION = 1
THEME_VERSION = 1

MSG_SANDBOX_DOWN = "沙箱（代码解释器）连不上"
MSG_OFFICE_DOWN = "转缩略图的服务（office 容器）连不上"

_import_lock = threading.Lock()


class SandboxDown(Exception):
    """沙箱连不上。"""


def built_in_id(slug: str) -> uuid.UUID:
    return uuid.UUID(ppt._tid(slug))


def split_tags(s: str | None) -> list[str]:
    return [x for x in (t.strip() for t in re.split("[,，]", s or "")) if x]


def clean_tags(tags: list[str]) -> str:
    """最多四个标签，每个最多 29 个字（加起来不超过 120）。"""
    return ",".join([t[:29] for x in tags for t in split_tags(x)][:4])


def type_labels(page_types: str | None) -> list[str]:
    return [ppt.TYPE_LABELS.get(t, t) for t in split_tags(page_types)]


def blocked(source: str | None, blocked_list: str) -> str | None:
    """来源是不是不许放进共享模板库的网站；是就返回那个网站。"""
    s = (source or "").lower()
    return next((d for d in re.split(r"[,，\s]+", blocked_list) if d and d.lower() in s), None) if s else None


# ── 系统自带的 ───────────────────────────────────────

@dataclass
class BuiltIn:
    slug: str
    name: str
    tags: list[str]
    path: Path
    source: str
    license: str
    credit: str | None
    slides: int
    cover: Path | None          # 目录里带的封面图（还没导入时先用它）


def template_dir(db: Session) -> Path:
    return Path(runtime_config.get_str(db, ppt.CONFIG_TEMPLATE_DIR, ppt.DEFAULT_TEMPLATE_DIR).strip() or ppt.DEFAULT_TEMPLATE_DIR)


def _warn_missing_files(db: Session, found: list[BuiltIn]) -> None:
    """自带模板的目录没挂上、文件没拷过来时，导入不会出错、只是少了模板：在日志里说清楚。"""
    folder = template_dir(db)
    if not found:
        log.warning("自带 PPT 模板的目录里没有能用的清单：%s（目录没挂进容器，或者没有 templates.json）", folder)
    elif missing := [b.path.name for b in found if not b.path.is_file()]:
        log.warning("自带 PPT 模板缺 %s 个文件（.pptx 不进 git，要手动拷到服务器的 %s）：%s",
                    len(missing), folder, "、".join(missing[:5]))


def built_ins(db: Session) -> list[BuiltIn]:
    """templates.json 里登记的；目录没挂上返回空。"""
    folder = template_dir(db)
    try:
        rows = json.loads((folder / "templates.json").read_text(encoding="utf-8")).get("templates") or []
    except (OSError, ValueError, AttributeError):
        return []
    out: list[BuiltIn] = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("id") or not r.get("file"):
            continue
        # 名字里带路径的一律只取文件名
        cover = folder / "previews" / Path(r["preview"]).name if isinstance(r.get("preview"), str) and r["preview"] else None
        out.append(BuiltIn(
            slug=str(r["id"]), name=str(r.get("name") or r["id"]), tags=[str(x) for x in r.get("tags") or []],
            path=folder / Path(str(r["file"])).name, source=str(r.get("source") or ""), license=str(r.get("license") or ""),
            credit=str(r.get("credit") or "") or None, slides=r["slides"] if isinstance(r.get("slides"), int) else 0,
            cover=cover if cover is not None and cover.is_file() else None))
    return out


@dataclass
class Own:
    """自由设计、自带主题：没有模板文件，样页在沙箱里现做。"""

    slug: str
    name: str
    tags: str
    kind: str                   # design / theme
    code: str
    version: int
    module: str                 # 沙箱里的哪个程序（出错时提示里说）
    script: str
    slides: int

    @property
    def stamp(self) -> dict[str, Any]:
        return {"theme": self.code, "version": self.version}


OWN_ONES = [Own(DESIGN_SLUG, ppt.DESIGN_NAME, ppt.DESIGN_TAGS, "design", "design", DESIGN_VERSION, "htslides",
                "import htslides\nhtslides.sample('out/sample.pptx')", 6)]
OWN_ONES += [Own(ppt.THEME_PREFIX + code, name, tags, "theme", code, THEME_VERSION, "htdeck",
                 f"import htdeck\nhtdeck.sample('{code}', 'out/sample.pptx')", 8) for code, name, tags in ppt.THEMES]
_OWN_ORDER = {o.slug: i for i, o in enumerate(OWN_ONES)}


def own_of(row: PptTemplate) -> Own | None:
    return next((o for o in OWN_ONES if o.slug == row.slug), None) if row.built_in else None


def all_rows(db: Session) -> list[PptTemplate]:
    """自由设计排第一，然后自带主题、上传的、系统自带的。"""
    return sorted(db.scalars(select(PptTemplate)).all(),
                  key=lambda t: (_OWN_ORDER.get(t.slug, 100) if t.built_in else 50, t.name))


# ── 分析、转缩略图 ───────────────────────────────────

def preview_key(template_id: uuid.UUID, page: int) -> str:
    return f"ppt-templates/{template_id.hex}/p{page}.jpg"


def has_previews(storage: FileStorage, row: PptTemplate) -> bool:
    return (row.previews or 0) > 0 and storage.exists(preview_key(row.id, 1))


def drop_files(storage: FileStorage, row: PptTemplate) -> None:
    if row.file_key:
        storage.delete(row.file_key)
    for n in range(1, (row.previews or 0) + 1):
        storage.delete(preview_key(row.id, n))


def _failed(row: PptTemplate, problem: str) -> None:
    row.status, row.problem = "failed", problem


def _render(db: Session, storage: FileStorage, row: PptTemplate, data: bytes) -> bool:
    rendered = services.office_render(db, "t.pptx", data, PREVIEW_WIDTH, PREVIEW_PAGES)
    if rendered is None or not rendered[0]:
        _failed(row, MSG_OFFICE_DOWN)
        return False
    pages = rendered[0]
    for n, page in enumerate(pages, start=1):
        storage.save_at(preview_key(row.id, n), page)
    for n in range(len(pages) + 1, (row.previews or 0) + 1):
        storage.delete(preview_key(row.id, n))
    row.previews, row.status, row.problem = len(pages), "ready", None
    return True


def prepare(db: Session, row: PptTemplate, data: bytes) -> None:
    """存文件、分析每页、转缩略图。分析不了标 failed（不给员工选）。沙箱连不上抛 SandboxDown（row 已经标好）。
    不提交最后的结果，调用的地方自己提交。"""
    storage = get_storage()
    if not row.file_key:
        row.file_key = storage.save(data, f"ppt-templates/{row.id.hex}.pptx")[0]
    row.size = len(data)
    url = services.sandbox_url(db)
    with releasing(db):
        try:
            r = services.sandbox_run(url, "import htppt, json\nprint(json.dumps(htppt.analyze('in/t.pptx'), ensure_ascii=False))",
                                     60, [services.SandFile("t.pptx", data)])
        except services.ServiceDown:
            _failed(row, MSG_SANDBOX_DOWN)
            raise SandboxDown from None
        if r.error is not None:
            return _failed(row, "分析不了：" + r.error[-300:])
        try:
            a = json.loads(r.stdout.strip())
        except ValueError:
            a = None
        if not isinstance(a, dict):
            return _failed(row, "分析结果读不懂")
        found = a.get("types") if isinstance(a.get("types"), list) else []
        types = [t for t in ppt.TYPES if t in found]
        row.slides = a["slides"] if isinstance(a.get("slides"), int) else 0
        row.page_types, row.analysis = ",".join(types), a
        if "cover" not in found or len(found) < 3:
            return _failed(row, "认出的页面太少（至少要有封面和两种内容页），这套模板没法自动套")
        _render(db, storage, row, data)


def prepare_own(db: Session, row: PptTemplate, own: Own) -> None:
    """自带主题、自由设计：沙箱里做一份样页，转缩略图。沙箱连不上抛 SandboxDown（row 已经标好）。"""
    storage = get_storage()
    url = services.sandbox_url(db)
    with releasing(db):
        try:
            r = services.sandbox_run(url, own.script, 90, [])
        except services.ServiceDown:
            _failed(row, MSG_SANDBOX_DOWN)
            raise SandboxDown from None
        data = next((f.data for f in r.files if f.name.lower().endswith(".pptx")), None)
        if r.error is not None or data is None:
            return _failed(row, "做样页出错：" + (r.error[-300:] if r.error is not None
                                               else f"没做出文件（沙箱里的 {own.module} 是不是旧的？重新构建 sandbox）"))
        old = row.file_key
        row.file_key = storage.save(data, f"ppt-templates/{row.id.hex}.pptx")[0]
        if old:
            storage.delete(old)
        row.size, row.slides, row.page_types = len(data), own.slides, ",".join(ppt.TYPES)
        if _render(db, storage, row, data):
            row.analysis = own.stamp


# ── 导入 ─────────────────────────────────────────────

def _built_in_row(db: Session, have: dict[str, PptTemplate], slug: str) -> PptTemplate:
    row = have.get(slug)
    if row is None:
        row = have[slug] = PptTemplate(id=built_in_id(slug), slug=slug, name=slug, built_in=True, enabled=True, created_at=utcnow())
        # 分析完才算数；中途断了（重启）留下的这一行不会给人选，下次导入重做
        row.status, row.problem = "failed", "还没分析完"
        db.add(row)
    return row


def import_built_in(db: Session) -> tuple[int, int]:
    """把还没导入的自带模板导进来。返回（导入了几套, 没成的几套）。沙箱连不上就停，剩下的都算没成，下次再试。
    已经有人在导入时什么都不做。"""
    if not _import_lock.acquire(blocking=False):
        return 0, 0
    try:
        storage = get_storage()
        have = {t.slug: t for t in db.scalars(select(PptTemplate).where(PptTemplate.built_in.is_(True))).all()}

        def done(slug: str) -> bool:
            row = have.get(slug)
            return row is not None and row.status == "ready" and has_previews(storage, row)

        todo: list[Own | BuiltIn] = [o for o in OWN_ONES if not (done(o.slug) and have[o.slug].analysis == o.stamp)]
        listed = built_ins(db)
        _warn_missing_files(db, listed)
        todo += [b for b in listed if not done(b.slug) and b.path.is_file()]
        added = 0
        for i, item in enumerate(todo):
            row = _built_in_row(db, have, item.slug)
            row.name = item.name[:60]
            try:
                if isinstance(item, Own):
                    row.tags, row.source, row.license, row.credit = item.tags, "", OWN, None
                    prepare_own(db, row, item)
                else:
                    row.tags, row.source, row.license, row.credit = ",".join(item.tags), item.source, item.license, item.credit
                    prepare(db, row, item.path.read_bytes())
            except SandboxDown:
                db.commit()
                return added, len(todo) - added
            except OSError as e:
                _failed(row, f"模板文件读不了：{e.strerror or type(e).__name__}")
            db.commit()
            if row.status == "ready":
                added += 1
            else:
                log.warning("自带 PPT 模板「%s」没导入成（第 %s 套）：%s", row.name, i + 1, row.problem)
        return added, len(todo) - added
    finally:
        _import_lock.release()


def repair_uploaded(db: Session) -> int:
    """上传的模板里缩略图丢了的，重新转一遍。返回修好几套。"""
    storage = get_storage()
    fixed = 0
    rows = db.scalars(select(PptTemplate).where(PptTemplate.built_in.is_(False), PptTemplate.status == "ready",
                                                PptTemplate.file_key.is_not(None))).all()
    for row in rows:
        if has_previews(storage, row) or not storage.exists(row.file_key or ""):
            continue
        try:
            prepare(db, row, storage.read(row.file_key or ""))
        except SandboxDown:
            db.rollback()                   # 只是这会儿连不上：别把好好的模板标成用不了
            return fixed
        db.commit()
        fixed += row.status == "ready"
    return fixed


# ── 给做 PPT 的工具用 ────────────────────────────────

@dataclass
class Usable:
    """一套能用的模板：``template`` 是 make_ppt 认的样子。"""

    template: ppt.Template
    slides: int
    page_types: str
    previews: int


def usable(db: Session) -> list[Usable]:
    """现在能用来做 PPT 的模板：自由设计、自带主题、上传的、系统自带的；停用的、分析没过的不算。

    系统自带的还没导入也能用（文件就在目录里）；自由设计和自带主题不靠模板文件，样页没做成也能用。"""
    storage = get_storage()
    rows = {t.slug: t for t in all_rows(db)}
    out: list[Usable] = []

    def add(row: PptTemplate | None, tpl: ppt.Template, slides: int, types: str, previews: int) -> None:
        if row is not None:
            tpl.id, tpl.name, tpl.tags = str(row.id), row.name, row.tags or ""
            slides, types, previews = row.slides or slides, row.page_types or types, row.previews or previews
        out.append(Usable(tpl, slides, types, previews))

    for o in OWN_ONES:
        row = rows.get(o.slug)
        if row is None or row.enabled:
            add(row, ppt.Template(str(built_in_id(o.slug)), o.name, o.tags, o.kind, theme=o.code if o.kind == "theme" else None),
                0, ",".join(ppt.TYPES), 0)
    for row in rows.values():
        if not row.built_in and row.enabled and row.status == "ready" and row.file_key:
            add(row, ppt.Template("", "", "", "file", path=str(storage.path(row.file_key)), license=row.license or "",
                                  credit=row.credit, source=row.source or ""), 0, "", 0)
    for b in sorted(built_ins(db), key=lambda x: x.name):
        row = rows.get(b.slug)
        if not b.path.is_file() or (row is not None and not (row.enabled and row.status == "ready")):
            continue
        add(row, ppt.Template(str(built_in_id(b.slug)), b.name, ",".join(b.tags), "file", path=str(b.path), license=b.license,
                              credit=b.credit, source=b.source), b.slides, "", 1 if b.cover else 0)
    return out


def templates_for_make_ppt(db: Session) -> list[ppt.Template]:
    """``app.tools.ppt.templates`` 该给出的清单（带上管理员上传的、去掉停用的）。"""
    return [u.template for u in usable(db)]


def _set_make_ppt_source(fn: Any) -> bool:
    register = getattr(ppt, "register_templates", None)
    if not callable(register):
        return False
    register(fn)
    return True


def wire_make_ppt() -> bool:
    """把上面这份清单登记给做 PPT 的工具。工具那边还没留这个口时返回 False（它照旧只认自带主题和目录里的模板）。"""
    return _set_make_ppt_source(templates_for_make_ppt)


def unwire_make_ppt() -> None:
    _set_make_ppt_source(None)


def cover_of(db: Session, template_id: uuid.UUID) -> Path | None:
    """系统自带、还没转缩略图的：目录里带的那张封面。"""
    return next((b.cover for b in built_ins(db) if built_in_id(b.slug) == template_id), None)
