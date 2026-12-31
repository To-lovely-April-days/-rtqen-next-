"""国家目录：把自带数据放进库里、后台查看和修改（老系统 Seeder.EnsureHazardDataAsync + HazardDataController）。"""
from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import func, insert, or_, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.hazard.models import ControlledChemical, HazardChemical, HazardProcess

log = logging.getLogger("rtqen.hazard")

DATA_DIR = Path(__file__).resolve().parent / "data"
PAGE_SIZE = 50

SOURCES = [
    "重点监管危险化工工艺目录（2013年完整版）：原国家安全监管总局 安监总管三〔2009〕116号、安监总管三〔2013〕3号",
    "危险化学品目录（2015版）：原国家安全监管总局等十部门公告 2015 年第 5 号；危险化学品分类信息表：安监总厅管三〔2015〕80号附件；柴油条目按应急管理部等十部门公告 2022 年第 8 号调整",
    "易制爆危险化学品名录（2017年版）：公安部",
    "易制毒化学品的分类和品种目录：《易制毒化学品管理条例》附表，含 2008、2012、2014、2017、2021 年增列公告",
]

_CAS = re.compile(r"\d{2,7}-\d{2}-\d")


def is_cas(s: str) -> bool:
    return _CAS.fullmatch((s or "").strip()) is not None


# ── 改了目录通知别人 ─────────────────────────────────────

_listeners: list[Callable[[], None]] = []


def on_change(fn: Callable[[], None]) -> None:
    """登记一个函数：目录的内容变了（后台改了、恢复原文了、自带数据放进去了）就调它。"""
    if fn not in _listeners:
        _listeners.append(fn)


def _changed() -> None:
    for fn in list(_listeners):
        try:
            fn()
        except Exception:  # noqa: BLE001  别人的监听出错不能连累这边的保存
            log.exception("国家目录变了，通知监听的时候出错")


# ── 自带数据 ─────────────────────────────────────────────

@lru_cache(maxsize=None)
def builtin(name: str) -> dict[str, Any]:
    """读一份自带数据（``processes`` / ``chemicals`` / ``precursors``）。读一次就留在内存里。"""
    with open(DATA_DIR / f"{name}.json", encoding="utf-8") as f:
        return json.load(f)


def _s(item: dict[str, Any], key: str) -> str | None:
    v = item.get(key)
    return v if isinstance(v, str) else None


_PROCESS_FIELDS = (("reaction_type", "reactionType"), ("monitor_units", "monitorUnits"), ("intro", "intro"),
                   ("hazards", "hazards"), ("typical", "typical"), ("params", "params"),
                   ("requirements", "requirements"), ("controls", "controls"))

_seed_lock = threading.Lock()


def ensure_processes(db: Session) -> bool:
    """18 类工艺：没有的补上；系统自带、没人改过的，内容和这版不同就换成这版；后台改过的一律不动。返回有没有动过库。"""
    data = builtin("processes")
    source = _s(data, "source") or "重点监管危险化工工艺目录"
    have = {p.no: p for p in db.scalars(select(HazardProcess)).all()}
    now = utcnow()
    changed = False
    for it in data["items"]:
        no = int(it["no"])
        p = have.get(no)
        values = {"name": _s(it, "name") or "", "source": source}
        values.update({col: _s(it, key) or "" for col, key in _PROCESS_FIELDS})
        if p is None:
            db.add(HazardProcess(id=new_id(), no=no, updated_at=now, **values))
            changed = True
            continue
        if p.updated_by_id is not None:
            continue
        if any(getattr(p, k) != v for k, v in values.items()):
            for k, v in values.items():
                setattr(p, k, v)
            p.updated_at = now
            changed = True
    return changed


def ensure_data(db: Session) -> None:
    """国家公布的目录放进库里。能反复调：化学品、易制爆易制毒只在表是空的时候整份导入（几千条），以后的调整走后台修改。"""
    with _seed_lock:
        changed = ensure_processes(db)
        now = utcnow()
        if db.scalar(select(HazardChemical.id).limit(1)) is None:
            rows = [{
                "id": new_id(), "seq": int(it["seq"]), "sub": bool(it["sub"]), "name": _s(it, "name") or "",
                "aliases": "；".join(a for a in it.get("aliases") or [] if a), "english": _s(it, "en"), "cas": _s(it, "cas"),
                "classes": "\n".join(c for c in it.get("classes") or [] if c), "toxic": bool(it.get("toxic")),
                "note": _s(it, "changed"), "updated_at": now, "updated_by_id": None,
            } for it in builtin("chemicals")["items"]]
            for i in range(0, len(rows), 1000):
                db.execute(insert(HazardChemical), rows[i:i + 1000])
            changed = True
        if db.scalar(select(ControlledChemical.id).limit(1)) is None:
            rows = [{"id": new_id(), "list": _s(it, "list"), "no": _s(it, "no"), "name": _s(it, "name"), "cas": _s(it, "cas"),
                     "category": _s(it, "cls"), "updated_at": now, "updated_by_id": None}
                    for it in builtin("precursors")["items"]]
            db.execute(insert(ControlledChemical), rows)
            changed = True
        if changed:
            db.commit()
            _changed()


def ensure_loaded(db: Session) -> None:
    """接口用：库里还没有目录（第一次启动没跑完、或者测试）就现在放进去；已经有了什么都不做。"""
    if (db.scalar(select(HazardProcess.id).limit(1)) is None or db.scalar(select(HazardChemical.id).limit(1)) is None
            or db.scalar(select(ControlledChemical.id).limit(1)) is None):
        ensure_data(db)


# ── 后台看 ───────────────────────────────────────────────

def _count(db: Session, model, *where) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*where)) or 0


def meta(db: Session) -> dict[str, Any]:
    return {
        "processes": _count(db, HazardProcess),
        "chemicals": _count(db, HazardChemical, HazardChemical.sub.is_(False)),
        "toxic": _count(db, HazardChemical, HazardChemical.sub.is_(False), HazardChemical.toxic.is_(True)),
        "explosive": _count(db, ControlledChemical, ControlledChemical.list == "yzb"),
        "drug": _count(db, ControlledChemical, ControlledChemical.list == "yzd"),
        "edited": (_count(db, HazardProcess, HazardProcess.updated_by_id.is_not(None))
                   + _count(db, HazardChemical, HazardChemical.updated_by_id.is_not(None))
                   + _count(db, ControlledChemical, ControlledChemical.updated_by_id.is_not(None))),
        "sources": SOURCES,
    }


def processes(db: Session) -> list[dict[str, Any]]:
    return [{
        "id": p.id, "no": p.no, "name": p.name, "reactionType": p.reaction_type, "monitorUnits": p.monitor_units,
        "intro": p.intro, "hazards": p.hazards, "typical": p.typical, "params": p.params,
        "requirements": p.requirements, "controls": p.controls, "source": p.source, "updatedAt": p.updated_at,
        "edited": p.updated_by_id is not None,
    } for p in db.scalars(select(HazardProcess).order_by(HazardProcess.no)).all()]


def _cut(s: str | None, n: int) -> str:
    return (s or "").strip()[:n]


def _process(db: Session, process_id: uuid.UUID) -> HazardProcess:
    p = db.get(HazardProcess, process_id)
    if p is None:
        raise ApiError.not_found("NOT_FOUND", "找不到这一类工艺")
    return p


def edit_process(db: Session, me: CurrentUser, process_id: uuid.UUID, body: dict[str, str | None]) -> None:
    p = _process(db, process_id)
    p.reaction_type = _cut(body.get("reaction_type"), 100)
    p.monitor_units = _cut(body.get("monitor_units"), 300)
    for name in ("intro", "hazards", "typical", "params", "requirements", "controls"):
        setattr(p, name, _cut(body.get(name), 4000))
    p.updated_by_id = me.id
    p.updated_at = utcnow()
    detail = {"No": p.no, "Name": p.name}
    db.commit()
    _changed()
    write_audit("hazard.process.edit", user=me, target_type="hazard_process", target_id=process_id, detail=detail)


def reset_process(db: Session, me: CurrentUser, process_id: uuid.UUID) -> None:
    """恢复成系统自带的原文（以后系统更新也会跟着更新）。"""
    p = _process(db, process_id)
    p.updated_by_id = None
    detail = {"No": p.no, "Name": p.name}
    db.flush()
    ensure_processes(db)
    db.commit()
    _changed()
    write_audit("hazard.process.reset", user=me, target_type="hazard_process", target_id=process_id, detail=detail)


def chemicals(db: Session, q: str | None, page: int = 1) -> dict[str, Any]:
    k = (q or "").strip()
    where = []
    if k:
        if re.fullmatch(r"[+-]?\d{1,9}", k):
            where.append(HazardChemical.seq == int(k))
        else:
            where.append(or_(HazardChemical.name.contains(k, autoescape=True),
                             HazardChemical.aliases.contains(k, autoescape=True), HazardChemical.cas == k,
                             func.lower(HazardChemical.english).contains(k.lower(), autoescape=True)))
    total = _count(db, HazardChemical, *where)
    page = max(1, page)
    rows = db.scalars(select(HazardChemical).where(*where)
                      .order_by(HazardChemical.seq, HazardChemical.sub, HazardChemical.name)
                      .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all()
    cas = [r.cas for r in rows if r.cas]
    ctl = db.execute(select(ControlledChemical.cas, ControlledChemical.list, ControlledChemical.category)
                     .where(ControlledChemical.cas.in_(cas))).all() if cas else []
    labels: dict[str, list[str]] = {}
    for c in ctl:
        label = "易制爆" if c.list == "yzb" else f"易制毒{c.category or ''}"
        if label not in labels.setdefault(c.cas, []):
            labels[c.cas].append(label)
    return {"total": total, "page": page, "size": PAGE_SIZE, "items": [{
        "id": r.id, "seq": r.seq, "sub": r.sub, "name": r.name, "aliases": r.aliases, "english": r.english, "cas": r.cas,
        "classes": r.classes, "toxic": r.toxic, "note": r.note, "edited": r.updated_by_id is not None,
        "controlled": labels.get(r.cas, []) if r.cas else [],
    } for r in rows]}


def edit_chemical(db: Session, me: CurrentUser, chemical_id: uuid.UUID, *, name: str | None, aliases: str | None,
                  cas: str | None, classes: str | None, toxic: bool) -> None:
    c = db.get(HazardChemical, chemical_id)
    if c is None:
        raise ApiError.not_found("NOT_FOUND", "找不到这一条")
    name = (name or "").strip()
    if not name:
        raise ApiError.rule("NAME", "品名不能空")
    cas = (cas or "").strip() or None
    if cas is not None and not is_cas(cas):
        raise ApiError.rule("CAS", "CAS 号格式不对（如 67-56-1）")
    c.name = name[:400]
    c.aliases = (aliases or "").strip()
    c.cas = cas
    c.classes = "\n".join(x.strip() for x in (classes or "").split("\n") if x.strip())
    c.toxic = bool(toxic)
    c.updated_by_id = me.id
    c.updated_at = utcnow()
    detail = {"Seq": c.seq, "Name": c.name}
    db.commit()
    _changed()
    write_audit("hazard.chemical.edit", user=me, target_type="hazard_chemical", target_id=chemical_id, detail=detail)


def controlled(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(select(ControlledChemical).order_by(ControlledChemical.list, ControlledChemical.category,
                                                          ControlledChemical.no)).all()
    return [{"id": c.id, "list": c.list, "no": c.no, "name": c.name, "cas": c.cas, "category": c.category} for c in rows]
