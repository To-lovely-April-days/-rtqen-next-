"""给工具那块用的两个入口。权限、数据范围、金额裁剪都在这里面做，工具不用再查一遍。

- ``query(db, user, **filters) -> list[dict]``：按条件查台账，一次最多 20 个。没有 ``project.search`` 抛 403；
  一个条件都没给抛 422 ``PROJECT_NO_CONDITION``（没有条件 = 要整张台账，不给）。
- ``query_result(...)``：同上，但多带 ``amountVisible`` / ``amountFilterIgnored`` / ``truncated``，要跟模型说明时用。
- ``catalog(db, user)``：台账里有哪些取值可以拿来当条件。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.projects import service
from app.modules.projects.models import DeliveryStatus, Project
from app.modules.projects.service import CHAT_LIMIT, ProjectSearch

# 条件的名字：左边是认的写法，右边是内部的名字
_ALIASES = {
    "customer": "customer_name", "customer_name": "customer_name", "customerName": "customer_name",
    "year_from": "year_from", "yearFrom": "year_from", "year_to": "year_to", "yearTo": "year_to",
    "device_type": "device_type", "deviceType": "device_type",
    "amount_min": "amount_min", "amountMin": "amount_min", "amount_max": "amount_max", "amountMax": "amount_max",
    "delivery_status": "delivery_status", "deliveryStatus": "delivery_status",
    "keyword": "keyword", "limit": "limit", "location_hint": "location_hint", "locationHint": "location_hint",
    "project_nos": "project_nos", "projectNos": "project_nos",
}


def _str(v: Any) -> str | None:
    s = "" if v is None else str(v).strip()
    return s or None


def _int(name: str, v: Any) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(str(v).strip())
    except ValueError:
        raise ApiError.rule("PROJECT_BAD_FILTER", f"条件 {name} 要是整数") from None


def _amount(name: str, v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        raise ApiError.rule("PROJECT_BAD_FILTER", f"条件 {name} 要是数字") from None
    if not d.is_finite():
        raise ApiError.rule("PROJECT_BAD_FILTER", f"条件 {name} 要是数字")
    return d


def build_request(**filters: Any) -> ProjectSearch:
    """把工具传来的条件整理成查询。不认识的条件直接报错（悄悄忽略一个条件 = 查得比用户要的宽）。"""
    f: dict[str, Any] = {}
    for k, v in filters.items():
        if k not in _ALIASES:
            raise TypeError(f"不认识的查询条件：{k}")
        f[_ALIASES[k]] = v
    status = None
    if _str(f.get("delivery_status")):
        status = service.parse_status(str(f["delivery_status"]))
        if status is None:
            raise ApiError.rule("PROJECT_BAD_FILTER", f"交付状态「{f['delivery_status']}」不认识，只能是进行中、已交付、已结项")
    nos = f.get("project_nos")
    if isinstance(nos, str):
        nos = [nos]
    limit = _int("limit", f.get("limit"))
    return ProjectSearch(
        customer_name=_str(f.get("customer_name")), year_from=_int("year_from", f.get("year_from")),
        year_to=_int("year_to", f.get("year_to")), device_type=_str(f.get("device_type")),
        amount_min=_amount("amount_min", f.get("amount_min")), amount_max=_amount("amount_max", f.get("amount_max")),
        delivery_status=status, keyword=_str(f.get("keyword")),
        limit=max(1, min(CHAT_LIMIT, CHAT_LIMIT if limit is None else limit)),
        location_hint=_str(f.get("location_hint")), project_nos=None if nos is None else [str(x) for x in nos])


def query_result(db: Session, user: CurrentUser, **filters: Any) -> dict[str, Any]:
    """按条件查台账。返回 ``{"rows", "amountVisible", "amountFilterIgnored", "truncated"}``。
    ``truncated``：正好查满了上限，可能还有，请用户加条件缩小。"""
    if not user.has(P.PROJECT_SEARCH):
        raise ApiError.forbidden("FORBIDDEN", "当前用户没有查项目台账的权限。")
    req = build_request(**filters)
    if not req.has_condition():
        raise ApiError.rule("PROJECT_NO_CONDITION", "没有给条件，不查整张台账。请给出客户、设备类型、年份或关键词再查。")
    result = service.search(db, user, req)
    result["truncated"] = len(result["rows"]) >= req.limit
    return result


def query(db: Session, user: CurrentUser, **filters: Any) -> list[dict[str, Any]]:
    """按条件查台账，返回项目行（camelCase，和 ``POST /api/projects/search`` 的 rows 一样）。

    条件：``customer``（客户名里的字）、``device_type``、``year_from`` / ``year_to``、``keyword``（项目编号、型号、规格里的字）、
    ``delivery_status``（InProgress / Delivered / Closed，或进行中 / 已交付 / 已结项）、``amount_min`` / ``amount_max``、
    ``location_hint``、``project_nos``、``limit``（最多 20）。没有机密密级的人，行里的 ``contractAmount`` 是 None，金额条件不起作用。
    """
    return query_result(db, user, **filters)["rows"]


def catalog(db: Session, user: CurrentUser, customer_contains: str = "") -> dict[str, Any]:
    """台账里有哪些取值可以拿来当条件::

        {"deviceTypes": [台账里出现过的设备类型], "years": [有项目的年份], "deliveryStatuses": [{"value", "label"}],
         "docCategories": [文档类别], "customers": [客户名]}

    客户名单不整份给：``customer_contains`` 给了至少 2 个字才按这几个字找，最多 20 个。
    没有 ``project.search`` 的人，台账里的东西（设备类型、年份、客户）都是空的。
    """
    out: dict[str, Any] = {"deviceTypes": [], "years": [], "customers": [], "docCategories": [],
                           "deliveryStatuses": [{"value": s, "label": DeliveryStatus.LABELS[s]} for s in DeliveryStatus.ALL]}
    try:
        from app.modules.vocab import service as vocab
        out["docCategories"] = vocab.values(db, vocab.VocabKeys.DOC_CATEGORY)
    except ImportError:
        pass
    if not user.has(P.PROJECT_SEARCH):
        return out
    mine = service._base(user).subquery()
    out["deviceTypes"] = sorted(db.scalars(select(mine.c.device_type).distinct().limit(200)).all())
    out["years"] = sorted(db.scalars(select(mine.c.year).distinct().limit(200)).all(), reverse=True)
    part = (customer_contains or "").strip()
    if len(part) >= 2:
        out["customers"] = sorted(db.scalars(select(mine.c.customer_name).where(
            mine.c.customer_name.contains(part, autoescape=True)).distinct().limit(CHAT_LIMIT)).all())
    return out


__all__ = ["CHAT_LIMIT", "Project", "build_request", "catalog", "query", "query_result"]
