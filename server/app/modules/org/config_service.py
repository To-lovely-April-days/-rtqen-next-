"""系统设置：看全部运行参数、改运行参数。照搬老系统 ConfigController.cs。改后下一次读就是新值，不用重启。"""
from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.config import settings
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.org import config_keys

_JWT_MINUTES = "auth.jwt_lifetime_minutes"


# 键名里单独有这几个词的也是密钥（sync.token、sync.accept_token）。按整个词认：max_tokens、context_tokens 是数量，不能盖
_SECRET_WORDS = {"token", "secret", "password", "passwd"}


def is_secret(key: str) -> bool:
    key = key.lower()
    return "api_key" in key or not _SECRET_WORDS.isdisjoint(re.split(r"[._-]", key))


def mask_if_secret(key: str, value: str) -> str:
    """密钥类配置只回显掩码（后 4 位），不把明文送回浏览器。"""
    if value and is_secret(key):
        return "••••" + (value[-4:] if len(value) > 4 else "")
    return value


def get_all(db: Session) -> dict[str, str]:
    values = runtime_config.get_all(db)
    # 登录多久过期：库里没存时实际用的是部署配置里的值，界面上显示这个才对
    values.setdefault(_JWT_MINUTES, str(settings.jwt_lifetime_minutes))
    return {k: mask_if_secret(k, v) for k, v in values.items() if k not in config_keys.SKIPPED_KEYS}


def _is_number(v: str) -> bool:
    try:
        float(v.strip())
    except ValueError:
        return False
    return v.strip().lower() not in ("nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity")


def set_values(db: Session, me: CurrentUser, values: dict[str, str]) -> None:
    # 没见过的键不收：打错键名悄悄存进去，界面显示改了、实际还是默认值，比报错更害人
    known = config_keys.known_keys()
    unknown = [k for k in values if k not in known]
    if unknown:
        raise ApiError.rule("CONFIG_UNKNOWN_KEY", f"未知配置键：{'、'.join(unknown)}")
    numeric = config_keys.numeric_keys()
    bad = [k for k, v in values.items() if k in numeric and not _is_number(v)]
    if bad:
        raise ApiError.rule("CONFIG_NOT_NUMERIC", f"这些键要求数值：{'、'.join(bad)}")
    # 取值固定的键：思考强度、默认档位、开关
    bad_choice = [k for k, v in values.items()
                  if config_keys.choices_of(k) is not None and v.strip() not in config_keys.choices_of(k)]  # type: ignore[operator]
    if bad_choice:
        shown = "、".join(f"{k}（可选 {' / '.join(config_keys.choices_of(k) or ())}）" for k in bad_choice)
        raise ApiError.rule("CONFIG_BAD_CHOICE", f"这些键的取值不对：{shown}")
    # 读的时候回显的是掩码，原样存回去会把真密钥盖成掩码
    if any(v.startswith("••") for v in values.values()):
        raise ApiError.rule("CONFIG_MASKED_VALUE",
                            "密钥字段回显的是掩码，不能原样保存；要更换密钥请输入新值，不改则不要提交该字段")
    for key, value in values.items():
        runtime_config.set_value(db, key, value, me.id)
    db.commit()
    # 改运行参数也要留痕
    write_audit("config.update", user=me, detail={"keys": list(values.keys())})
