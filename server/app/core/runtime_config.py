"""运行参数（sys_config 表）：界面可改，改后下一次读就是新值。

各块自己的默认值用 ``register_defaults({...})`` 登记；库里有值就盖过默认值。
值一律当字符串用（和老系统一样），要数字用 ``get_int``。
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.core.db import utcnow

# 默认值（老系统 RuntimeConfig.Defaults 里账号这块用到的；其余各块自己登记）
DEFAULTS: dict[str, str] = {
    "app.drive_only": "on",       # 老系统现阶段默认只开资料夹（系统管理员不受影响）
    "auth.self_signup": "off",
}


def register_defaults(values: dict[str, str]) -> None:
    DEFAULTS.update(values)


def _model():
    from app.modules.accounts.models import SysConfig  # 放这里引，免得地基和账号块互相绕
    return SysConfig


def get_value(db: Session, key: str) -> str | None:
    row = db.get(_model(), key)
    if row is not None and row.value is not None:
        v = row.value
        return v if isinstance(v, str) else str(v)
    return DEFAULTS.get(key)


def get_str(db: Session, key: str, fallback: str) -> str:
    v = get_value(db, key)
    return fallback if v is None else v


def get_int(db: Session, key: str, fallback: int) -> int:
    try:
        return int((get_value(db, key) or "").strip())
    except ValueError:
        return fallback


def get_float(db: Session, key: str, fallback: float) -> float:
    try:
        return float((get_value(db, key) or "").strip())
    except ValueError:
        return fallback


def get_all(db: Session) -> dict[str, str]:
    merged = dict(DEFAULTS)
    for row in db.query(_model()).all():
        if row.value is not None:
            merged[row.key] = row.value if isinstance(row.value, str) else str(row.value)
    return merged


def set_value(db: Session, key: str, value: str, updated_by: uuid.UUID | None = None) -> None:
    """改一项（不提交，调用的地方自己 db.commit()）。"""
    model = _model()
    row = db.get(model, key)
    if row is None:
        db.add(model(key=key, value=value, updated_at=utcnow(), updated_by=updated_by))
    else:
        row.value = value
        row.updated_at = utcnow()
        row.updated_by = updated_by
