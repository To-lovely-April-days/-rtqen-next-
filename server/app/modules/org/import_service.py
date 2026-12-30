"""整批导入组织架构，可以反复跑。照搬老系统 OrgImportService.cs。

新建的账号都是「员工」角色（没有就建一个：能交资料、能用内部问答，以后在「角色与功能权限」里改），
默认口令，登录后必须先改；已有的账号口令、账号名、角色不动，只把部门和职位对上名单。
名单里没有的账号、部门只列出来，不停用也不删。拿不准是不是同一个人的不建也不改，列出来给人核对。
全部在一个事务里，出错整批不落；dry_run 只算不存。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.security import hash_password
from app.modules.accounts.models import AppUser, Department, Position, Role
from app.modules.accounts.permissions import Classification, PermissionKeys, UserKind
from app.modules.org import avatar_service, avatars, match, names, rules

STAFF_ROLE = "staff"
DINGTALK = "dingtalk"


@dataclass
class ImportDept:
    key: str
    name: str
    parent_key: str | None = None
    head_key: str | None = None


@dataclass
class ImportUser:
    """dept_keys：这个人在名单里挂的全部部门（dept_key 是其中选定的那个）。已有账号现在的部门在这里面就不挪。
    title：职位名，名单里没有就不填、不动。
    avatar：头像的图片地址。None 是名单里不带头像（表格导入），不动；空字符串是这个人没设头像，清掉。"""

    key: str
    username: str
    display_name: str
    dept_key: str | None = None
    dept_keys: list[str] | None = None
    title: str | None = None
    avatar: str | None = None


@dataclass
class ImportData:
    """source = "dingtalk"：名单是从钉钉接口拉的，key 是钉钉里的编号（部门 dept_id、人员 userid），认上了记在部门和账号上，
    以后按编号认；账号名是按姓名现算的，新建时挑一个没被占的。binds：人工指定的「账号名 → 钉钉人员编号」（重名分不清时用）。"""

    company: str | None = None
    departments: list[ImportDept] = field(default_factory=list)
    users: list[ImportUser] = field(default_factory=list)
    source: str | None = None
    binds: dict[str, str] | None = None


def run_import(db: Session, me: CurrentUser, data: ImportData, default_password: str | None,
               dry_run: bool) -> dict[str, Any]:
    if len(default_password or "") < 8:
        raise ApiError.rule("PASSWORD_TOO_SHORT", "默认口令至少 8 位")
    try:
        report, audit_detail, stale = _run(db, me, data, default_password or "", dry_run)
    except Exception:
        db.rollback()
        raise
    if dry_run:
        db.rollback()
        return report
    db.commit()
    write_audit("org.import", user=me, detail=audit_detail)
    for token in stale:
        avatar_service.delete(token)
    return report


def _run(db: Session, me: CurrentUser, data: ImportData, default_password: str,
         dry_run: bool) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    # 钉钉接口同步：key 是钉钉里的编号，认上了就记在账号和部门上，以后按编号认
    ding = data.source == DINGTALK
    company_id = me.company_id
    problems: list[str] = []
    dept_changes: list[str] = []

    # ── 部门：先上级后下级。导入文件：同一上级下同名的照旧用。
    #    钉钉同步：先按钉钉的部门编号认（钉钉里改名、挪位置，这里跟着改）；还没编号的按「上级 + 名字」认，认上了记下编号 ──
    by_key: dict[str, ImportDept] = {}
    for d in data.departments:
        by_key.setdefault(d.key, d)
    dept_id: dict[str, uuid.UUID] = {}
    existing: list[Department] = list(db.scalars(select(Department).where(Department.company_id == company_id)).all())
    counts = {"created": 0, "reused": 0, "order": 0}

    def resolve(key: str, seen: set[str]) -> uuid.UUID | None:
        if key in dept_id:
            return dept_id[key]
        d = by_key.get(key)
        if d is None or key in seen:
            problems.append(f"部门「{key}」的上级找不到或成环，挂到最外层")
            return None
        seen.add(key)
        parent = resolve(d.parent_key, seen) if d.parent_key is not None else None
        name = d.name.strip()
        hit = next((x for x in existing if x.ding_dept_id == key), None) if ding else None
        if hit is not None:
            if hit.name != name:
                dept_changes.append(f"部门改名：{hit.name} → {name}")
                hit.name = name
            if hit.parent_id != parent:
                parent_name = next((x.name for x in existing if x.id == parent), None) if parent is not None else None
                dept_changes.append(f"部门「{name}」挪到「{parent_name or '最上层'}」下面")
                hit.parent_id = parent
            counts["reused"] += 1
        else:
            hit = next((x for x in existing
                        if x.parent_id == parent and x.name == name and (not ding or x.ding_dept_id is None)), None)
            # 公司本身（最上面那层）名字对不上时：系统里最上层只有一个还没对上号的部门，就认它，名字改成钉钉里的
            if hit is None and ding and d.parent_key is None:
                tops = [x for x in existing if x.parent_id is None and x.ding_dept_id is None]
                if len(tops) == 1:
                    hit = tops[0]
                    dept_changes.append(f"部门改名：{hit.name} → {name}")
                    hit.name = name
                    counts["reused"] += 1
                    hit.ding_dept_id = key
                    dept_id[key] = hit.id
                    return hit.id
            if hit is None:
                hit = Department(id=new_id(), company_id=company_id, name=name, parent_id=parent,
                                 ding_dept_id=key if ding else None, sort_order=counts["order"], created_at=utcnow())
                counts["order"] += 1
                db.add(hit)
                existing.append(hit)
                counts["created"] += 1
            else:
                counts["reused"] += 1
                if ding:
                    hit.ding_dept_id = key
        dept_id[key] = hit.id
        return hit.id

    for d in data.departments:
        resolve(d.key, set())
    if ding:
        gone = [x.name for x in existing if x.ding_dept_id is not None and x.ding_dept_id not in by_key]
        if gone:
            dept_changes.append(f"钉钉里已经没有、系统里还在的部门（没动）：{'、'.join(gone)}")

    # ── 角色：员工 ──
    role = db.scalar(select(Role).where(Role.code == STAFF_ROLE))
    role_created = role is None
    if role is None:
        role = Role(
            id=new_id(), code=STAFF_ROLE, name="员工",
            classifications=[Classification.INTERNAL, Classification.PUBLIC],
            permissions=[PermissionKeys.CORPUS_UPLOAD, PermissionKeys.QA_INTERNAL, PermissionKeys.QA_PUBLIC],
            note="导入组织架构时建的默认角色：能交资料、能用内部问答（开着「只开资料夹」时只有资料夹）。按需在这里改。",
        )
        db.add(role)

    # ── 账号：先和已有的对上号。已有的：口令、账号名、角色都不动，只把部门和职位对上名单；
    #    新的：默认口令、登录后必须先改；拿不准是不是同一个人的：不建也不改，列出来给人核对。
    #    认人：钉钉同步先看账号上记的钉钉编号；没记过的（第一次）和导入文件一样看账号名 + 姓名（见 match.py） ──
    pw_hash = hash_password(default_password)   # 同一个默认口令，算一次就行；本人第一次登录就得改掉
    incoming: list[ImportUser] = []
    seen_keys: set[str] = set()
    for u in data.users:
        if u.key in seen_keys:
            continue
        seen_keys.add(u.key)
        # 钉钉同步的账号名是按姓名现算的，要新建时再挑一个没被占的；导入文件的账号名是定好的，先看合不合规
        if ding or rules.username_ok(u.username.strip()):
            incoming.append(u)
        else:
            problems.append(f"「{u.display_name}」的账号名「{u.username.strip()}」不合规（3–32 位字母、数字或 _ . -），没建")
    lowered = list({u.username.strip().lower() for u in incoming})
    users: list[AppUser] = list(db.scalars(select(AppUser).where(or_(
        func.lower(AppUser.username).in_(lowered),
        (AppUser.company_id == company_id) & (AppUser.kind == UserKind.EMPLOYEE)))).all())
    users_by_id = {u.id: u for u in users}

    def mine(x: AppUser) -> bool:
        return x.company_id == company_id and x.kind == UserKind.EMPLOYEE

    # 钉钉编号 → 账号。先处理人工指定的对应关系（重名分不清时用），再收已经记过编号的
    linked: dict[str, AppUser] = {}
    taken_names = names.NameSet()
    if ding:
        keys = {u.key for u in incoming}
        for bind_name, bind_id in (data.binds or {}).items():
            bind_name = bind_name.strip()
            bind_id = bind_id.strip()
            acct = next((x for x in users if mine(x) and x.username.lower() == bind_name.lower()), None)
            if acct is None:
                problems.append(f"指定「{bind_name} = {bind_id}」没处理：系统里没有 {bind_name} 这个员工账号")
            elif bind_id not in keys:
                problems.append(f"指定「{bind_name} = {bind_id}」没处理：钉钉名单里没有这个编号")
            elif any(x.id != acct.id and x.ding_user_id == bind_id for x in users):
                problems.append(f"指定「{bind_name} = {bind_id}」没处理：这个钉钉编号已经对到别的账号上了")
            else:
                acct.ding_user_id = bind_id
        for x in users:
            if mine(x) and x.ding_user_id:
                linked.setdefault(x.ding_user_id, x)
        for n in db.scalars(select(AppUser.username)).all():
            taken_names.add(n)
    to_match = [u for u in incoming if u.key not in linked]
    candidates = [x for x in users if mine(x) and not x.ding_user_id] if ding else users
    matches = {m.key: m for m in match.match(
        [match.Incoming(u.key, u.username, u.display_name) for u in to_match],
        [match.Existing(x.id, x.username, x.display_name) for x in candidates],
        guessed=ding)}

    positions: list[Position] = list(db.scalars(select(Position).where(Position.company_id == company_id)).all())
    staff_role_id = role.id
    user_id: dict[str, uuid.UUID] = {}
    existing_names: list[str] = []
    new_names: list[str] = []
    moved: list[str] = []
    matched: set[uuid.UUID] = set()
    users_created = positions_created = titles_set = avatars_set = 0
    stale_avatars: list[str] = []   # 换了、清掉了头像的：服务器存的旧图，落库以后删
    dept_names = {d.id: d.name for d in existing}
    for u in incoming:
        person = u.display_name.strip()
        who = f"「{person}」（钉钉编号 {u.key}）" if ding else f"「{person}」"
        dept = dept_id.get(u.dept_key) if u.dept_key is not None else None
        is_new = False
        if u.key in linked:
            user = linked[u.key]
        else:
            m = matches[u.key]
            if m.kind == match.CONFLICT:
                problems.append(f"{who}没建也没改：{m.why}")
                continue
            if m.kind == match.NEW:
                account = names.free(u.username.strip(), taken_names) if ding else u.username.strip()
                if not rules.username_ok(account):
                    problems.append(f"{who}没建：算出来的账号名「{account}」不合规（3–32 位字母、数字或 _ . -）")
                    continue
                user = AppUser(
                    id=new_id(), username=account, display_name=person, password_hash=pw_hash, must_change_password=True,
                    kind=UserKind.EMPLOYEE, role_id=staff_role_id, company_id=company_id, department_id=dept,
                    department=dept_names.get(dept) if dept is not None else None,
                    ding_user_id=u.key if ding else None, is_active=True, created_at=utcnow(),
                )
                db.add(user)
                users_created += 1
                new_names.append(f"{account}（{person}）")
                is_new = True
            else:
                user = users_by_id[m.user_id]  # type: ignore[index]
        if not is_new:
            if not mine(user):
                problems.append(f"{who}没建也没改：账号 {user.username} 不是本公司的员工账号")
                continue
            matched.add(user.id)
            existing_names.append(f"{user.username}（{user.display_name}）")
            if ding and not user.ding_user_id:
                user.ding_user_id = u.key
            # 一个人在名单里挂几个部门时，现在的部门是其中之一就不挪（管理员特意挑过的，不来回改）
            stays = user.department_id is not None and u.dept_keys is not None and any(
                dept_id.get(k) == user.department_id for k in u.dept_keys)
            if dept is not None and user.department_id != dept and not stays:
                was = (dept_names.get(user.department_id) or "（部门已删）") if user.department_id is not None else "未分配"
                now_name = dept_names.get(dept)
                moved.append(f"{user.display_name}（{user.username}）：{was} → {now_name}")
                user.department_id = dept
                user.department = now_name
        user_id[u.key] = user.id

        # 头像：名单里带了才动（钉钉同步带，表格导入不带）。只记地址，图片等第一次有人看时再下载存一份
        if u.avatar is not None:
            avatar = u.avatar.strip() if avatars.avatar_usable(u.avatar) else None
            if user.avatar_url != avatar:
                stale = avatars.avatar_token(user.id, user.avatar_url)
                if stale is not None:
                    stale_avatars.append(stale)
                user.avatar_url = avatar
                avatars_set += 1

        # 职位：名单里写了才设。按「部门 + 职位名」找，没有就建一个（通过后的角色先给「员工」，管理岗不勾，以后在职位里改）
        title = (u.title or "").strip()[:60]
        at = user.department_id
        if title and at is not None:
            pos = next((p for p in positions if p.department_id == at and p.name.lower() == title.lower()), None)
            if pos is None:
                pos = Position(id=new_id(), company_id=company_id, name=title, department_id=at, role_id=staff_role_id,
                               is_manager=False, is_active=True, sort_order=len(positions), created_at=utcnow())
                db.add(pos)
                positions.append(pos)
                positions_created += 1
            if user.position_id != pos.id:
                user.position_id = pos.id
                titles_set += 1

    # 部门改了名的，账号上记的部门名跟着改
    for x in users:
        if mine(x) and x.department_id is not None and x.department_id in dept_names \
                and x.department != dept_names[x.department_id]:
            x.department = dept_names[x.department_id]
    # 系统里在用、这次名单没对上的员工账号：只列出来，不停用也不删
    not_in_source = [f"{x.username}（{x.display_name}）" for x in sorted(
        (x for x in users if mine(x) and x.is_active and x.id not in matched), key=lambda x: x.username)]

    # ── 主管 ──
    heads = 0
    for d in data.departments:
        if d.head_key is None or d.key not in dept_id:
            continue
        head = user_id.get(d.head_key)
        if head is None:
            problems.append(f"「{d.name}」的主管不在这批账号里，没设")
            continue
        dept_row = next(x for x in existing if x.id == dept_id[d.key])
        if dept_row.head_user_id == head:
            continue
        dept_row.head_user_id = head
        heads += 1

    db.flush()   # 预览也过一遍库的约束（比如账号名重了），和真导时报的一样
    report = {
        "dryRun": dry_run, "deptsCreated": counts["created"], "deptsExisting": counts["reused"],
        "usersCreated": users_created, "usersExisting": existing_names, "headsSet": heads,
        "roleName": role.name, "roleCreated": role_created, "problems": problems,
        "usersMoved": moved, "positionsCreated": positions_created, "titlesSet": titles_set,
        "notInSource": not_in_source, "usersNew": new_names, "deptChanges": dept_changes, "avatarsSet": avatars_set,
    }
    audit_detail = {
        "source": "dingtalk" if ding else "file", "deptsCreated": counts["created"], "usersCreated": users_created,
        "heads": heads, "existing": len(existing_names), "roleCreated": role_created, "moved": len(moved),
        "positionsCreated": positions_created, "titlesSet": titles_set, "deptChanges": len(dept_changes),
        "avatarsSet": avatars_set,
    }
    return report, audit_detail, stale_avatars
