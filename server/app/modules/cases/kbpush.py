"""把故障案例放进知识库，并让两边一直对得上。

老系统是把每条案例写成一个分块，塞进私有库里一份「虚拟文件」。现在分块归知识库（RAGFlow）管，改成这样：

- **本公司的案例库**：键 ``fault-cases:<公司编号>``。每条案例是里面的一份小文件（正文就是 ``rules.render`` 写出来的那段）。
  录入就放进去（本公司马上查得到，不等审核）；改了案例就换掉那份；删了就拿掉。
- **集团共享案例库**：键 ``fault-cases-shared``。总部审核通过的案例放进去，正文末尾多一行「来源公司、录入时间」。
  改过再审核通过就换掉；公司撤回、总部那条删掉时一起拿掉。

知识库只认「整份文件」，没有「改其中一段」，所以「换掉」= 先传新的、再删旧的（先传后删：新的没传成时旧的还在）。

知识库连不上不拦业务：案例照存，行上记 ``kb_dirty`` / ``shared_kb_dirty``，后台（``retry_dirty``）隔一会儿补一次。

这两个库不在「资料管理」的资料库清单里，所以助手的「搜索资料」查不到它们；查案例走这块自己的工具（``tools.py``）
和 ``/api/cases/search``，权限是 ``case.read``。
"""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.beijing import to_beijing
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import Company
from app.modules.cases import rules
from app.modules.cases.models import CaseSyncStatus, FaultCase
from app.modules.documents import kbsync

log = logging.getLogger("rtqen.cases.kb")

SHARED_KEY = "fault-cases-shared"
SHARED_NAME = "集团共享故障案例"


def local_key(company_id: uuid.UUID) -> str:
    return f"fault-cases:{company_id}"


def local_name(db: Session, company_id: uuid.UUID) -> str:
    company = db.get(Company, company_id)
    label = (company.short_name or company.name) if company is not None else ""
    return f"故障案例（{label}）" if label else "故障案例"


def text_of(case: FaultCase) -> str:
    return rules.render(case.case_no, case.device_model, case.alarm_code, case.phenomenon, case.cause_analysis,
                        case.steps, case.spare_parts, case.result, case.extra or None)


def shared_text_of(case: FaultCase, source_company: str | None) -> str:
    """进共享库的正文：末尾标上是哪家公司的、哪天录的。"""
    return text_of(case) + f"\n来源公司：{source_company or '-'}　录入时间：{to_beijing(case.created_at):%Y-%m-%d}"


_BAD_NAME = re.compile(r'[\\/:*?"<>|\s]+')


def file_name(case: FaultCase) -> str:
    model = _BAD_NAME.sub("-", case.device_model).strip("-")[:40]
    return f"故障案例-{case.case_no}-{model}.txt" if model else f"故障案例-{case.case_no}.txt"


def _meta(case: FaultCase, *, shared: bool, source_company: str | None = None) -> dict[str, Any]:
    return {
        "kind": "fault_case", "scope": "shared" if shared else "local",
        "case_id": str(case.id), "case_no": case.case_no, "device_model": case.device_model,
        "alarm_code": case.alarm_code or "", "company_id": str(case.company_id),
        "source_company": source_company or "", "level": "Internal",
    }


def _drop(kb: KbGateway, dataset_id: str | None, doc_id: str | None) -> bool:
    """从知识库拿掉一份。本来就没有算成功；知识库连不上返回 False。"""
    if not dataset_id or not doc_id:
        return True
    try:
        kb.delete_document(dataset_id, doc_id)
        return True
    except KeyError:
        return True
    except Exception as e:  # noqa: BLE001 真知识库抛的是它自己的错
        log.warning("从知识库拿掉故障案例那份文件没成（%s / %s）：%s", dataset_id, doc_id, e)
        return False


def _put(kb: KbGateway, key: str, name: str, filename: str, text: str, meta: dict[str, Any]) -> tuple[str, str]:
    dataset_id = kb.ensure_dataset(key, name)
    doc_id = kb.upload_document(dataset_id, filename, text.encode("utf-8"), meta)
    try:
        kb.parse(dataset_id, [doc_id])
    except Exception:
        _drop(kb, dataset_id, doc_id)       # 编号还没记下：不删的话每重试一次就多一份
        raise
    return dataset_id, doc_id


def push_local(db: Session, kb: KbGateway, case: FaultCase) -> bool:
    """把这条案例（现在的内容）放进本公司的案例库，换掉原来那份。不提交，调用的地方自己提交。"""
    old = (case.kb_dataset_id, case.kb_doc_id)
    try:
        dataset_id, doc_id = _put(kb, local_key(case.company_id), local_name(db, case.company_id),
                                  file_name(case), text_of(case), _meta(case, shared=False))
    except Exception as e:  # noqa: BLE001 知识库出什么错都不能让录入失败
        log.warning("故障案例 %s 没放进知识库，后台会再试：%s", case.case_no, e)
        case.kb_dirty = True
        return False
    case.kb_dataset_id, case.kb_doc_id, case.kb_dirty = dataset_id, doc_id, False
    if old[1] and old[1] != doc_id:
        kbsync.remove(db, kb, old[0], old[1])
    return True


def source_label(db: Session, case: FaultCase) -> str | None:
    """来源公司怎么写：别家交来的用它交来时写的；这一套自己人录的用本公司的简称。"""
    if case.source_company:
        return case.source_company
    company = db.get(Company, case.company_id)
    return (company.short_name or company.name) if company is not None else None


def push_shared(db: Session, kb: KbGateway, case: FaultCase) -> bool:
    """审核通过：放进集团共享案例库，换掉原来那份。不提交。"""
    old = (case.shared_kb_dataset_id, case.shared_kb_doc_id)
    source = source_label(db, case)
    try:
        dataset_id, doc_id = _put(kb, SHARED_KEY, SHARED_NAME, file_name(case), shared_text_of(case, source),
                                  _meta(case, shared=True, source_company=source))
    except Exception as e:  # noqa: BLE001
        log.warning("故障案例 %s 没放进集团共享案例库，后台会再试：%s", case.case_no, e)
        case.shared_kb_dirty = True
        return False
    case.shared_kb_dataset_id, case.shared_kb_doc_id, case.shared_kb_dirty = dataset_id, doc_id, False
    if old[1] and old[1] != doc_id:
        kbsync.remove(db, kb, old[0], old[1])
    return True


def drop_local(kb: KbGateway, case: FaultCase) -> bool:
    ok = _drop(kb, case.kb_dataset_id, case.kb_doc_id)
    if ok:
        case.kb_dataset_id = case.kb_doc_id = None
    return ok


def drop_shared(kb: KbGateway, case: FaultCase) -> bool:
    ok = _drop(kb, case.shared_kb_dataset_id, case.shared_kb_doc_id)
    if ok:
        case.shared_kb_dataset_id = case.shared_kb_doc_id = None
    return ok


def retry_dirty(db: Session, kb: KbGateway, limit: int = 50) -> int:
    """把「知识库那边还没跟上」的案例补一遍，返回补上了几条。不提交。"""
    rows = db.scalars(select(FaultCase).where(or_(FaultCase.kb_dirty.is_(True), FaultCase.shared_kb_dirty.is_(True)))
                      .order_by(FaultCase.updated_at).limit(limit)).all()
    fixed = 0
    for case in rows:
        ok = True
        if case.kb_dirty:
            # 总部从别家收来的案例只进共享库，不进本公司的库
            ok = push_local(db, kb, case) if not case.is_received else _clear_local_flag(case)
        if case.shared_kb_dirty:
            if case.sync_status == CaseSyncStatus.SHARED:
                ok = push_shared(db, kb, case) and ok
            else:
                case.shared_kb_dirty = False     # 已经不是「通过」了，不用再放
        fixed += 1 if ok else 0
    return fixed


def _clear_local_flag(case: FaultCase) -> bool:
    case.kb_dirty = False
    return True
