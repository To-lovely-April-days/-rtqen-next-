"""功能权限键和内置角色代号（照搬老系统 PermissionKeys.cs）。界面按这些字符串藏菜单，一个字都不能改。"""
from __future__ import annotations


class PermissionKeys:
    QA_INTERNAL = "qa.internal"            # 检索问答（内部库，按角色密级过滤）
    QA_PUBLIC = "qa.public"                # 检索问答（公开库）
    PROJECT_SEARCH = "project.search"      # 历史项目检索
    TRANSLATE = "translate"                # 中英翻译
    CASE_WRITE = "case.write"              # 故障案例录入
    CASE_READ = "case.read"                # 故障案例检索
    CASE_REVIEW = "case.review"            # 故障案例审核（总部审核人）
    TICKET_HANDLE = "ticket.handle"        # 报修工单处理（售后）
    CUSTOMER_SELF = "customer.self"        # 客户自助：本人工单与设备
    CORPUS_MANAGE = "corpus.manage"        # 语料管理：上传、解析、分块检视与编辑
    CORPUS_UPLOAD = "corpus.upload"        # 往资料库上传文件
    KB_MANAGE = "kb.manage"                # 知识库管理：建库、同步、发布、撤回
    META_MANAGE = "meta.manage"            # 元数据与词表、台账、术语维护
    TEMPLATE_MANAGE = "template.manage"    # 模板与条款库管理
    USER_MANAGE = "user.manage"            # 用户与权限管理
    SYSTEM_CONFIG = "system.config"        # 系统设置：模型、运行参数、备份、远程接入
    AUDIT_READ = "audit.read"              # 审计查询与使用统计
    PRICE_VIEW = "price.view"              # 查看采购价格
    PRICE_MANAGE = "price.manage"          # 管理价格库


ALL_PERMISSIONS: frozenset[str] = frozenset(
    v for k, v in vars(PermissionKeys).items() if k.isupper() and isinstance(v, str)
)

# 功能已经去掉的权限（按模板出文档、拼报价合同）。老库的角色里可能还带着：读出来时不给看，存回来时丢掉，不报错
RETIRED_PERMISSIONS: frozenset[str] = frozenset({"generate.doc", "generate.contract"})


class RoleCodes:
    PRESALES = "presales"
    AFTERSALES = "aftersales"
    CUSTOMER = "customer"
    ADMIN = "admin"
    HQ_REVIEWER = "hq_reviewer"   # 总部审核人：账号只在总部那套里有
    PURCHASING = "purchasing"     # 采购：维护价格库


class Classification:
    """密级。接口上是这三个字符串；老库 role.classifications 里存的是 0/1/2。"""

    CONFIDENTIAL = "Confidential"   # 机密：售前可见，售后不可见（报价、合同、金额）
    INTERNAL = "Internal"
    PUBLIC = "Public"
    ALL = ("Confidential", "Internal", "Public")   # 下标就是老库里存的数


class UserKind:
    EMPLOYEE = "Employee"
    CUSTOMER = "Customer"
    ALL = ("Employee", "Customer")


class AuditResult:
    SUCCESS = "Success"
    DENIED = "Denied"
    FAILED = "Failed"


class ConfigKeys:
    """sys_config 里账号这块用到的键（其余各块自己定义自己的）。"""

    JWT_LIFETIME_MINUTES = "auth.jwt_lifetime_minutes"
    DRIVE_ONLY = "app.drive_only"
    SELF_SIGNUP = "auth.self_signup"
