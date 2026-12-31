"""谁能看哪份资料。老系统 DocAccess / DocViewer / DownloadDenyReason / VisibilityDeny / 检索 SQL 里的条件都搬到这里。

一条总规矩：查资料挡住的东西，换个接口不能就拿得到。所以下载、预览、读原文、查资料都走这个文件。

给工具那块用的两个入口（和 app/tools/access.py 里占位的签名一样）::

    from app.modules.documents.access import allowed_scope, can_read

    dataset_ids, document_ids, post_filter = allowed_scope(db, user)
    chunks = kb.retrieve(question, dataset_ids, document_ids, top_k=...)   # dataset_ids 是空的就别查了
    chunks = [c for c in chunks if post_filter(c)]                         # 回来的每条再核一遍

    if not can_read(db, user, document): ...                                # 读原文、下载前

- ``allowed_scope`` 返回的 ``document_ids``：None = 这几个库里的文件他全都能查；列表 = 只能查这些（知识库那边的文件编号）。
- 一个请求里要查好几次时，用 ``Access(db, user)``，组织架构只算一次。
- 知识库那边的文件编号 → 我们的文件：``Access(db, user).document_for(chunk.doc_id)``。

两套规则有一处不一样，是老系统就有的，这里照旧：
- 打开 / 下载（``can_read``）：自己传的总能打开；资料管理员（corpus.manage）不看「谁能看」那一层；
  审批人能打开归他审的、还没审过的文件。
- 查资料（``allowed_scope``）：只有审过、读完、没下架的；「谁能看」那一层对资料管理员也照查。

没分享的（可见范围是「仅自己」，用户 2026-12-31 定的）：只有上传人自己能看，主管、资料管理员都不行，
名字也不露；不用审，传完自己就能用。分享出去时才交主管审，审过了别人才看得到；审的这段时间自己照常能查。
凡是列文件给别人看的地方，都要带上 ``not_private_to_others``。
"""
from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import utcnow
from app.core.deps import CurrentUser
from app.modules.accounts.models import AppUser, Department
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.accounts.permissions import RoleCodes
from app.modules.documents import orgtree
from app.modules.documents.enums import DocVisibility, KbTier, ParseStatus, ReviewStatus
from app.modules.documents.models import DocShare, Document, DocumentKb, KnowledgeBase

# 拒绝的原因（只进操作记录；对外一律是同一句含糊的话，不透露文件的情况）
DENY_WITHDRAWN = "withdrawn"
DENY_NOT_REVIEWED = "not_reviewed"
DENY_CLASSIFICATION = "classification_out_of_scope"
DENY_COMPANY = "company_out_of_scope"
DENY_REVIEWER_PRIVATE = "reviewer_no_private_access"
DENY_TIER = "tier_out_of_scope"
DENY_VISIBILITY = "visibility"

MSG_FORBIDDEN_DOCUMENT = "你没有查看该文档的权限。本次请求已被记录。"


# ── 能看谁交的「不对全公司」的资料 ───────────────────────────

@dataclass(frozen=True)
class DocViewer:
    """当前这个人能看哪些人交的「不对全公司」的资料。

    owner_ok：本人 + 他当主管管着的人（本部门及下级部门），只用在分享出去了的；dept_ok：再加上同部门的同事；
    dept_chain：自己所在部门和它的各级上级（别人分享给其中任何一个，自己都能查到）。
    """

    me: uuid.UUID
    owner_ok: frozenset[uuid.UUID]
    dept_ok: frozenset[uuid.UUID]
    dept_chain: tuple[uuid.UUID, ...] = ()

    @classmethod
    def of(cls, me: uuid.UUID, head_over: Iterable[uuid.UUID], dept_mates: Iterable[uuid.UUID],
           dept_chain: Iterable[uuid.UUID] | None = None) -> "DocViewer":
        owner = frozenset(head_over) | {me}
        chain: list[uuid.UUID] = []
        for d in dept_chain or ():
            if d not in chain:
                chain.append(d)
        return cls(me, owner, owner | frozenset(dept_mates), tuple(chain))

    def can_see(self, visibility: str, uploaded_by: uuid.UUID, shared_to: Iterable[uuid.UUID] | None = None) -> bool:
        """shared_to：可见范围是「指定部门」时分享给的部门。"""
        if visibility == DocVisibility.OWNER:
            return uploaded_by == self.me      # 没分享的只有自己，主管也不行
        if visibility == DocVisibility.DEPARTMENT:
            return uploaded_by in self.dept_ok
        if visibility == DocVisibility.DEPARTMENTS:
            return uploaded_by in self.owner_ok or any(d in self.dept_chain for d in (shared_to or ()))
        return True

    @staticmethod
    def chain_of(department_id: uuid.UUID | None, nodes: Sequence[orgtree.Node]) -> list[uuid.UUID]:
        """我所在部门和各级上级：nodes 是本公司的部门树。"""
        return orgtree.chain_of(department_id, nodes)


# ── 审批范围 ─────────────────────────────────────────────

@dataclass(frozen=True)
class ApprovalScope:
    """当前用户能处理哪些人提交的事项。all=True：资料管理员，全部。"""

    all: bool
    user_ids: frozenset[uuid.UUID]
    is_head: bool

    def covers(self, user_id: uuid.UUID) -> bool:
        return self.all or user_id in self.user_ids

    @property
    def is_approver(self) -> bool:
        return self.all or self.is_head


@dataclass(frozen=True)
class ApproverInfo:
    """某人提交的事项交给谁：主管名；None 表示交资料管理员。本人是主管时 auto_approve=True。"""

    auto_approve: bool
    approver_name: str | None


def company_nodes(db: Session, company_id: uuid.UUID) -> list[orgtree.Node]:
    rows = db.execute(select(Department.id, Department.parent_id, Department.head_user_id, Department.name)
                      .where(Department.company_id == company_id)).all()
    return [orgtree.Node(r[0], r[1], r[2], r[3]) for r in rows]


def approval_scope(db: Session, me: CurrentUser, nodes: Sequence[orgtree.Node] | None = None) -> ApprovalScope:
    everything = me.has(P.CORPUS_MANAGE)
    nodes = company_nodes(db, me.company_id) if nodes is None else nodes
    if not orgtree.is_head(nodes, me.id):
        return ApprovalScope(everything, frozenset(), False)
    depts = orgtree.scope_of(nodes, me.id)
    users = db.scalars(select(AppUser.id).where(AppUser.department_id.in_(depts), AppUser.id != me.id)).all()
    return ApprovalScope(everything, frozenset(users), True)


def is_head(db: Session, user_id: uuid.UUID) -> bool:
    """这个人是不是某个部门的主管（主管自己上传的直接通过）。"""
    return db.scalar(select(Department.id).where(Department.head_user_id == user_id).limit(1)) is not None


def approver_for(db: Session, user_id: uuid.UUID, company_id: uuid.UUID) -> ApproverInfo:
    nodes = company_nodes(db, company_id)
    if orgtree.is_head(nodes, user_id):
        return ApproverInfo(True, None)
    dept_id = db.scalar(select(AppUser.department_id).where(AppUser.id == user_id))
    dept = orgtree.approver_dept_for(nodes, dept_id, user_id)
    if dept is None or dept.head_user_id is None:
        return ApproverInfo(False, None)
    name = db.scalar(select(AppUser.display_name).where(AppUser.id == dept.head_user_id))
    return ApproverInfo(False, name)


def viewer_of(db: Session, me: CurrentUser, scope: ApprovalScope | None = None,
              nodes: Sequence[orgtree.Node] | None = None) -> DocViewer:
    nodes = company_nodes(db, me.company_id) if nodes is None else nodes
    scope = approval_scope(db, me, nodes) if scope is None else scope
    dept = db.scalar(select(AppUser.department_id).where(AppUser.id == me.id))
    mates = [] if dept is None else db.scalars(select(AppUser.id).where(AppUser.department_id == dept)).all()
    return DocViewer.of(me.id, scope.user_ids, mates, DocViewer.chain_of(dept, nodes))


def scope_mark(db: Session) -> str:
    """最近一次有人改分享范围的时间。按人缓存文件名的地方（首页、推荐）把它放进缓存的名字里，收回分享才能立刻生效。"""
    at = db.scalar(select(func.max(Document.scope_changed_at)))
    return f"{at.isoformat() if at is not None else '-'}:{runtime_config.get_str(db, SCOPE_MARK, '')}"


SCOPE_MARK = "documents.scope_mark"


def bump_scope_mark(db: Session) -> None:
    """文件彻底删掉时叫一下：记录没了，上面那个「最近的时间」会倒回去，旧缓存又对得上了。不提交。"""
    runtime_config.set_value(db, SCOPE_MARK, utcnow().isoformat())


def is_private(doc: Document) -> bool:
    """没分享的：只有上传人自己能看。"""
    return doc.visibility == DocVisibility.OWNER


def private_to_others(doc: Document, me: uuid.UUID) -> bool:
    """别人没分享的文件：对我来说就当不存在。"""
    return is_private(doc) and doc.uploaded_by_id != me


def not_private_to_others(me: uuid.UUID) -> Any:
    """列文件时用的条件：别人没分享的一律不列（资料管理员也一样）。"""
    return or_(Document.visibility != DocVisibility.OWNER, Document.uploaded_by_id == me)


def visible_clause(viewer: DocViewer) -> Any:
    """查库用的条件：只留这个人能查到的（按可见范围；「指定部门」看 doc_share）。"""
    owner = list(viewer.owner_ok)
    dept = list(viewer.dept_ok)
    chain = list(viewer.dept_chain)
    shared = exists(select(DocShare.document_id).where(DocShare.document_id == Document.id,
                                                       DocShare.department_id.in_(chain)))
    return or_(
        Document.visibility == DocVisibility.COMPANY,
        and_(Document.visibility == DocVisibility.OWNER, Document.uploaded_by_id == viewer.me),
        and_(Document.visibility == DocVisibility.DEPARTMENT, Document.uploaded_by_id.in_(dept)),
        and_(Document.visibility == DocVisibility.DEPARTMENTS, or_(Document.uploaded_by_id.in_(owner), shared)),
    )


# ── 能查哪几层的库 ───────────────────────────────────────

def tier_scope(me: CurrentUser) -> list[str]:
    """查资料时能进哪几层库。总部审核人不能进任何公司的私有库：这是数据范围，不是权限开关。"""
    tiers: list[str] = []
    if me.has(P.QA_INTERNAL):
        tiers.append(KbTier.SHARED)
        if me.role_code != RoleCodes.HQ_REVIEWER:
            tiers.append(KbTier.PRIVATE)
    if me.has(P.QA_PUBLIC):
        tiers.append(KbTier.PUBLIC)
    return tiers


def download_deny_reason(me: CurrentUser, doc: Document, kb: KnowledgeBase | None = None) -> str | None:
    """打开 / 下载被拒的原因（进操作记录）；None 是放行。判断的先后和老系统一样，不能换。"""
    kb = kb if kb is not None else doc.kb
    if doc.is_withdrawn:
        return DENY_WITHDRAWN   # 下架即停止对外可见
    # 自己上传的：自己总能打开（不管审没审、开没开「只开资料夹」）
    if doc.uploaded_by_id == me.id and kb is not None and kb.company_id == me.company_id:
        return None
    # 还没审核通过的：只有上传人自己和资料管理员能打开
    if doc.review != ReviewStatus.APPROVED and doc.uploaded_by_id != me.id and not me.has(P.CORPUS_MANAGE):
        return DENY_NOT_REVIEWED
    if doc.classification not in me.classifications:
        return DENY_CLASSIFICATION
    if kb is None:
        return DENY_COMPANY
    # 公司归属：私有库和公开库属本公司；共享库属集团
    if kb.tier != KbTier.SHARED and kb.company_id != me.company_id:
        return DENY_COMPANY
    # 总部审核人没有任何私有库的通道
    if kb.tier == KbTier.PRIVATE and me.role_code == RoleCodes.HQ_REVIEWER:
        return DENY_REVIEWER_PRIVATE
    # 能交资料的就是内部员工（客户没有这项）：开着「只开资料夹」时内部问答权限被收掉，不能因此打不开内部资料
    internal = me.has(P.QA_INTERNAL) or me.has(P.CORPUS_UPLOAD) or me.has(P.CORPUS_MANAGE) or me.has(P.KB_MANAGE)
    if kb.tier != KbTier.PUBLIC and not internal:
        return DENY_TIER   # 客户拿到编号也下不了私有库里密级标「公开」的文件
    return None


class Access:
    """一个请求里的「这个人能看什么」。组织架构只算一次，后面反复用。"""

    def __init__(self, db: Session, me: CurrentUser) -> None:
        self.db = db
        self.me = me
        self._nodes: list[orgtree.Node] | None = None
        self._scope: ApprovalScope | None = None
        self._viewer: DocViewer | None = None

    @property
    def nodes(self) -> list[orgtree.Node]:
        if self._nodes is None:
            self._nodes = company_nodes(self.db, self.me.company_id)
        return self._nodes

    @property
    def scope(self) -> ApprovalScope:
        if self._scope is None:
            self._scope = approval_scope(self.db, self.me, self.nodes)
        return self._scope

    @property
    def viewer(self) -> DocViewer:
        if self._viewer is None:
            self._viewer = viewer_of(self.db, self.me, self.scope, self.nodes)
        return self._viewer

    # ── 打开 / 下载 ──
    def shared_to(self, doc: Document) -> list[uuid.UUID] | None:
        if doc.visibility != DocVisibility.DEPARTMENTS:
            return None
        return list(self.db.scalars(select(DocShare.department_id).where(DocShare.document_id == doc.id)).all())

    def visibility_deny(self, doc: Document) -> str | None:
        """没分享的只有本人能打开；分享出去的按范围，资料管理员管资料要看，放行。"""
        if private_to_others(doc, self.me.id):
            return DENY_VISIBILITY
        if (doc.visibility == DocVisibility.COMPANY or doc.uploaded_by_id == self.me.id
                or self.me.has(P.CORPUS_MANAGE)):
            return None
        return None if self.viewer.can_see(doc.visibility, doc.uploaded_by_id, self.shared_to(doc)) else DENY_VISIBILITY

    def read_deny_reason(self, doc: Document) -> str | None:
        """打开、下载、看图、读原文都按这个判断。None 是放行。"""
        deny = download_deny_reason(self.me, doc)
        # 审批人要打开原件看全文才能审
        if deny == DENY_NOT_REVIEWED and self.scope.covers(doc.uploaded_by_id):
            deny = None
        return deny or self.visibility_deny(doc)

    def can_read(self, doc: Document) -> bool:
        return self.read_deny_reason(doc) is None

    # ── 查资料 ──
    def _kb_sets(self, kb_ids: Iterable[uuid.UUID] | None) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
        """（主库放在这些库里的能查，挂进这些库里的也能查）。"""
        tiers = tier_scope(self.me)
        if not tiers or not self.me.classifications:
            return set(), set()
        wanted = set(kb_ids) if kb_ids else None
        primary: set[uuid.UUID] = set()
        attached: set[uuid.UUID] = set()
        rows = self.db.execute(select(KnowledgeBase.id, KnowledgeBase.tier, KnowledgeBase.company_id)
                               .where(KnowledgeBase.is_active.is_(True), KnowledgeBase.tier.in_(tiers))).all()
        for kb_id, tier, company_id in rows:
            if wanted is not None and kb_id not in wanted:
                continue
            if tier == KbTier.SHARED or company_id == self.me.company_id:
                primary.add(kb_id)
            if company_id == self.me.company_id:
                attached.add(kb_id)
        return primary, attached

    def _search_clause(self, primary: set[uuid.UUID], attached: set[uuid.UUID]) -> Any:
        in_attached = exists(select(DocumentKb.document_id).where(DocumentKb.document_id == Document.id,
                                                                  DocumentKb.kb_id.in_(list(attached))))
        return and_(
            Document.parse_status == ParseStatus.PARSED,
            Document.is_withdrawn.is_(False),
            # 自己资料夹里读过的，分享出去等着审的时候自己照常能查
            or_(Document.review == ReviewStatus.APPROVED,
                and_(Document.in_drive.is_(True), Document.uploaded_by_id == self.me.id)),
            Document.classification.in_(list(self.me.classifications)),
            visible_clause(self.viewer),
            or_(Document.kb_id.in_(list(primary)), in_attached),
        )

    def searchable_ids(self, kb_ids: Iterable[uuid.UUID] | None = None) -> set[uuid.UUID]:
        """这个人查资料时能查到的全部文件（我们自己的编号）。"""
        primary, attached = self._kb_sets(kb_ids)
        if not primary and not attached:
            return set()
        return set(self.db.scalars(select(Document.id).where(self._search_clause(primary, attached))).all())

    def can_search(self, doc: Document, kb_ids: Iterable[uuid.UUID] | None = None) -> bool:
        """这一份现在能不能出现在这个人的查找结果里（每次都重新查库）。"""
        primary, attached = self._kb_sets(kb_ids)
        if not primary and not attached:
            return False
        return self.db.scalar(select(Document.id).where(Document.id == doc.id,
                                                        self._search_clause(primary, attached))) is not None

    def document_for(self, kb_doc_id: str) -> Document | None:
        """知识库那边的文件编号 → 我们的文件。"""
        return self.db.scalar(select(Document).where(Document.kb_doc_id == kb_doc_id))

    def allowed_scope(self, kb_ids: Iterable[uuid.UUID] | None = None,
                      only_ids: Iterable[uuid.UUID] | None = None,
                      ) -> tuple[list[str], list[str] | None, Callable[[Any], bool]]:
        """查资料前先算范围。返回（知识库的库编号，知识库的文件编号或 None，逐条复核的函数）。

        - 库编号是空的：这个人什么都查不到，别去查了；
        - 文件编号是 None：这几个库里的文件他全能查；是列表：只在这些文件里查；
        - 复核函数：收一条查出来的段（有 ``doc_id``），当场重新查库，这个人现在还能不能看这份文件。
        - ``kb_ids``：只在这几个库里查（我们的库编号）；``only_ids``：再收窄到这几份文件（我们的文件编号）。
        """
        kb_ids = list(kb_ids) if kb_ids else None
        only = set(only_ids) if only_ids is not None else None

        def reject(_chunk: Any) -> bool:
            return False

        primary, attached = self._kb_sets(kb_ids)
        if not primary and not attached:
            return [], [], reject
        q = select(Document.id, Document.kb_dataset_id, Document.kb_doc_id).where(
            self._search_clause(primary, attached), Document.kb_doc_id.is_not(None),
            Document.kb_dataset_id.is_not(None))
        rows = [r for r in self.db.execute(q).all() if only is None or r[0] in only]
        if not rows:
            return [], [], reject
        dataset_ids = sorted({r[1] for r in rows})
        allowed = {r[2] for r in rows}
        # 这几个库里放着的文件是不是全在允许的里面：是就不用一份份点名
        everything = set(self.db.scalars(select(Document.kb_doc_id).where(
            Document.kb_dataset_id.in_(dataset_ids), Document.kb_doc_id.is_not(None))).all())
        document_ids = None if everything == allowed else sorted(allowed)

        checked: dict[str, bool] = {}

        def post_filter(chunk: Any) -> bool:
            kb_doc_id = getattr(chunk, "doc_id", None)
            if not kb_doc_id:
                return False
            if kb_doc_id not in checked:
                doc = self.document_for(kb_doc_id)
                ok = doc is not None and (only is None or doc.id in only) and self.can_search(doc, kb_ids)
                checked[kb_doc_id] = ok
            return checked[kb_doc_id]

        return dataset_ids, document_ids, post_filter


# ── 给别的模块直接调的 ───────────────────────────────────

def can_read(db: Session, user: CurrentUser, document: Document) -> bool:
    """这个人能不能打开这份文件（下载、预览、读原文）。"""
    return Access(db, user).can_read(document)


def read_deny_reason(db: Session, user: CurrentUser, document: Document) -> str | None:
    return Access(db, user).read_deny_reason(document)


def allowed_scope(db: Session, user: CurrentUser, kb_ids: Iterable[uuid.UUID] | None = None,
                  ) -> tuple[list[str], list[str] | None, Callable[[Any], bool]]:
    """见 ``Access.allowed_scope``。"""
    return Access(db, user).allowed_scope(kb_ids)
