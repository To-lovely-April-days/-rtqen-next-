"""第一次启动时放进库里的东西：公司、内置角色、系统管理员、部署时给的配置。照搬老系统 Seeder.cs。

已经初始化过的库只补「采购」角色（后来加的）；管理员改过的角色权限不会被改回来。
资料库、词表、技能这些归各自的模块（各模块写自己的 seed.py）。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import new_id, utcnow
from app.core.security import hash_password
from app.modules.accounts.models import AppUser, Company, Role, SysConfig
from app.modules.accounts.permissions import Classification as C
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.accounts.permissions import RoleCodes

ORDER = 0  # 最先跑：别的模块的初始数据要用公司和角色


def _ensure_purchasing(db: Session) -> None:
    """采购角色（价格库上线时加的）。已经有了就什么都不做。"""
    if db.scalar(select(Role.id).where(Role.code == RoleCodes.PURCHASING)) is not None:
        return
    db.add(Role(
        id=new_id(), code=RoleCodes.PURCHASING, name="采购", is_system=True,
        classifications=[C.INTERNAL, C.PUBLIC],
        permissions=[P.QA_INTERNAL, P.QA_PUBLIC, P.CORPUS_UPLOAD, P.PRICE_VIEW, P.PRICE_MANAGE],
    ))
    admin = db.scalar(select(Role).where(Role.code == RoleCodes.ADMIN))
    if admin is not None:
        perms = list(admin.permissions or [])
        for p in (P.PRICE_VIEW, P.PRICE_MANAGE):
            if p not in perms:
                perms.append(p)
        admin.permissions = perms
    db.commit()


def seed(db: Session) -> None:
    if db.scalar(select(Company.id).limit(1)) is not None:
        _ensure_purchasing(db)
        return

    company = Company(id=new_id(), code=settings.seed_company_code, name=settings.seed_company_name,
                      short_name=settings.seed_company_short_name, created_at=utcnow())
    db.add(company)

    # 角色能看的密级和功能权限
    all_levels = [C.CONFIDENTIAL, C.INTERNAL, C.PUBLIC]
    admin = Role(
        id=new_id(), code=RoleCodes.ADMIN, name="系统管理员", is_system=True, classifications=all_levels,
        # 管理员默认也能用聊天；不想让管理员用，在后台角色里去掉 qa.* 两项
        permissions=[P.CORPUS_MANAGE, P.KB_MANAGE, P.META_MANAGE, P.TEMPLATE_MANAGE, P.USER_MANAGE,
                     P.SYSTEM_CONFIG, P.AUDIT_READ, P.CORPUS_UPLOAD, P.QA_INTERNAL, P.QA_PUBLIC],
        note="问答默认开着；不想让管理员用聊天，在角色里去掉「内部资料问答」「公开资料问答」",
    )
    db.add_all([
        Role(id=new_id(), code=RoleCodes.PRESALES, name="售前工程师", is_system=True, classifications=all_levels,
             permissions=[P.QA_INTERNAL, P.QA_PUBLIC, P.PROJECT_SEARCH, P.GENERATE, P.GENERATE_CONTRACT,
                          P.TRANSLATE, P.CASE_READ, P.CORPUS_UPLOAD]),
        Role(id=new_id(), code=RoleCodes.AFTERSALES, name="售后工程师", is_system=True,
             classifications=[C.INTERNAL, C.PUBLIC],
             permissions=[P.QA_INTERNAL, P.QA_PUBLIC, P.PROJECT_SEARCH, P.TRANSLATE, P.CASE_READ, P.CASE_WRITE,
                          P.TICKET_HANDLE, P.CORPUS_UPLOAD]),
        Role(id=new_id(), code=RoleCodes.CUSTOMER, name="外部客户", is_system=True, classifications=[C.PUBLIC],
             permissions=[P.QA_PUBLIC, P.CUSTOMER_SELF]),
        admin,
        # 总部审核人：只看共享库，账号只应在总部那套里有
        Role(id=new_id(), code=RoleCodes.HQ_REVIEWER, name="总部审核人", is_system=True,
             classifications=[C.INTERNAL, C.PUBLIC],
             permissions=[P.QA_INTERNAL, P.QA_PUBLIC, P.CASE_REVIEW, P.CORPUS_UPLOAD]),
    ])
    db.commit()
    _ensure_purchasing(db)

    db.add(AppUser(
        id=new_id(), username=settings.seed_admin_username, display_name="系统管理员",
        password_hash=hash_password(settings.seed_admin_password),
        role_id=admin.id, company_id=company.id, created_at=utcnow(),
        # 初始口令写在部署文件里，经手的人都看得到：第一次登录后先改掉（本机开发的开关开着时不用）
        must_change_password=not settings.jwt_allow_insecure_dev_key,
    ))
    # 部署时给的配置（SEED_CONFIG）：第一次初始化直接写进 sys_config；以后改配置一律走界面
    for key, value in settings.seed_config.items():
        if value:
            db.add(SysConfig(key=key, value=str(value), updated_at=utcnow()))
    db.commit()
