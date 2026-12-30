"""组织这块要别的块帮忙的两件事，由那边在自己引入时登记进来；没登记时这边有说得清的退路。

1. 文件审批（资料那块登记）::

       from app.modules.org import hooks
       hooks.register_file_review(pending=..., approve=..., reject=..., history=...)

   - ``pending(db, me) -> list[dict]``：本公司全部「待审」的文件，每条是给界面的那一行（camelCase），
     里面必须有 ``uploadedById``，有客户名的带 ``customerName``。范围由组织这块按部门再筛。
   - ``approve(db, me, doc_ids) -> int`` / ``reject(db, me, doc_ids, reason) -> int``：通过 / 驳回，返回处理了几份。
     范围自己查：``app.modules.org.service.scope_of(db, me).covers(上传人)``。
   - ``history(db, me) -> list[dict]``：我审过的文件，每条 ``{"kind":"file","id","title","review","note","at","by"}``。

   没登记：待审文件是空的；点通过 / 驳回回 501。

2. 客户名单（词表那块登记）::

       hooks.register_customer_directory(names=..., add=..., rename=...)

   - ``names(db, me) -> list[str]``：名单里在用的客户名。
   - ``add(db, me, name) -> None``：加进名单（停用过的同名项直接启用）。不要自己提交。
   - ``rename(db, me, old, new, requested_by_id) -> None``：申请通过时改了名，申请人用旧名交的文件跟着改。不要自己提交。

   没登记：名单就用「已经通过的新增客户申请」那张表顶着（直接新增的也记成一条已通过的申请）。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

_file_review: dict[str, Callable[..., Any]] = {}
_customer_dir: dict[str, Callable[..., Any]] = {}


def register_file_review(*, pending: Callable[..., list[dict]], approve: Callable[..., int],
                         reject: Callable[..., int], history: Callable[..., list[dict]] | None = None) -> None:
    _file_review.clear()
    _file_review.update(pending=pending, approve=approve, reject=reject)
    if history is not None:
        _file_review["history"] = history


def register_customer_directory(*, names: Callable[..., list[str]], add: Callable[..., None],
                                rename: Callable[..., None] | None = None) -> None:
    _customer_dir.clear()
    _customer_dir.update(names=names, add=add)
    if rename is not None:
        _customer_dir["rename"] = rename


def clear() -> None:
    """测试用：把登记的都拿掉。"""
    _file_review.clear()
    _customer_dir.clear()


def file_review(name: str) -> Callable[..., Any] | None:
    return _file_review.get(name)


def customer_dir(name: str) -> Callable[..., Any] | None:
    return _customer_dir.get(name)
