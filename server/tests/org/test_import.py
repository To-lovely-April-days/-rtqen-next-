"""整批导入组织架构（表格导出的名单）：建部门建账号、反复跑、认人、不乱动已有的。名字都是编的。"""
import json

from sqlalchemy import select

from app.modules.accounts.models import AppUser, Department, Position, Role
from app.modules.org import export_file

PASSWORD = "htlab1208"


def _data():
    return {
        "company": "示例公司",
        "departments": [
            {"key": "c", "name": "示例公司", "parentKey": None, "headKey": "p0"},
            {"key": "t", "name": "技术部", "parentKey": "c", "headKey": "p1"},
            {"key": "g", "name": "工艺组", "parentKey": "t", "headKey": None},
            {"key": "s", "name": "销售部", "parentKey": "c", "headKey": "nobody"},
        ],
        "users": [
            {"key": "p0", "username": "lizong", "displayName": "李总", "deptKey": "c", "deptKeys": ["c"]},
            {"key": "p1", "username": "linzhiyuan", "displayName": "林致远", "deptKey": "t", "deptKeys": ["t", "s"],
             "title": "技术总监"},
            {"key": "p2", "username": "suwanqing", "displayName": "苏婉清", "deptKey": "g", "deptKeys": ["g"],
             "title": "工艺工程师"},
            {"key": "p3", "username": "坏的", "displayName": "账号名不合规", "deptKey": "s"},
        ],
    }


def _import(c, data, dry=False, password=PASSWORD):
    r = c.post("/api/departments/import" + ("?dryRun=true" if dry else ""), json={"data": data, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def test_preview_saves_nothing_then_import_creates_everything(admin_client, db, audit_rows, login_as):
    r = _import(admin_client, _data(), dry=True)
    assert r["dryRun"] is True and (r["deptsCreated"], r["usersCreated"], r["headsSet"]) == (4, 3, 2)
    assert db.scalars(select(Department)).all() == []
    assert db.scalar(select(Role).where(Role.code == "staff")) is None
    assert audit_rows("org.import") == []

    r = _import(admin_client, _data())
    assert set(r) == {"dryRun", "deptsCreated", "deptsExisting", "usersCreated", "usersExisting", "headsSet", "roleName",
                      "roleCreated", "problems", "usersMoved", "positionsCreated", "titlesSet", "notInSource", "usersNew",
                      "deptChanges", "avatarsSet"}
    assert (r["dryRun"], r["deptsCreated"], r["deptsExisting"], r["usersCreated"], r["headsSet"]) == (False, 4, 0, 3, 2)
    assert (r["roleName"], r["roleCreated"], r["positionsCreated"], r["titlesSet"], r["avatarsSet"]) == ("员工", True, 2, 2, 0)
    assert r["usersNew"] == ["lizong（李总）", "linzhiyuan（林致远）", "suwanqing（苏婉清）"]
    assert r["problems"] == ["「账号名不合规」的账号名「坏的」不合规（3–32 位字母、数字或 _ . -），没建",
                             "「销售部」的主管不在这批账号里，没设"]
    assert r["notInSource"] == ["admin（系统管理员）"]

    db.expire_all()
    depts = {d.name: d for d in db.scalars(select(Department)).all()}
    assert depts["工艺组"].parent_id == depts["技术部"].id and depts["技术部"].parent_id == depts["示例公司"].id
    assert all(d.ding_dept_id is None for d in depts.values())          # 表格导入不记钉钉编号
    lin = db.scalar(select(AppUser).where(AppUser.username == "linzhiyuan"))
    assert depts["技术部"].head_user_id == lin.id and depts["销售部"].head_user_id is None
    assert (lin.department, lin.must_change_password, lin.ding_user_id, lin.kind) == ("技术部", True, None, "Employee")
    staff = db.scalar(select(Role).where(Role.code == "staff"))
    assert lin.role_id == staff.id and staff.permissions == ["corpus.upload", "qa.internal", "qa.public"]
    assert staff.classifications == ["Internal", "Public"]
    pos = db.get(Position, lin.position_id)
    assert (pos.name, pos.department_id, pos.role_id, pos.is_manager) == ("技术总监", depts["技术部"].id, staff.id, False)
    assert audit_rows("org.import")[0].detail["source"] == "file"

    # 新账号用默认口令能登录，但得先改口令
    c = login_as("linzhiyuan", PASSWORD)
    assert c.profile["mustChangePassword"] is True
    assert c.get("/api/profile").status_code == 403


def test_running_again_changes_nothing_and_never_touches_passwords_or_roles(admin_client, db, make_user):
    _import(admin_client, _data())
    lin = db.scalar(select(AppUser).where(AppUser.username == "linzhiyuan"))
    old_hash = lin.password_hash
    presales = db.scalar(select(Role).where(Role.code == "presales"))
    lin.role_id = presales.id           # 管理员后来给他换了角色
    db.commit()

    r = _import(admin_client, _data(), password="another-default-9")
    assert (r["deptsCreated"], r["deptsExisting"], r["usersCreated"], r["headsSet"]) == (0, 4, 0, 0)
    assert (r["roleCreated"], r["positionsCreated"], r["titlesSet"], r["usersMoved"]) == (False, 0, 0, [])
    assert r["usersExisting"] == ["lizong（李总）", "linzhiyuan（林致远）", "suwanqing（苏婉清）"]
    db.expire_all()
    lin = db.scalar(select(AppUser).where(AppUser.username == "linzhiyuan"))
    assert lin.password_hash == old_hash and lin.role_id == presales.id
    assert len(db.scalars(select(Department)).all()) == 4


def test_moves_people_but_not_when_the_current_department_is_one_of_theirs(admin_client, db):
    _import(admin_client, _data())
    data = _data()
    data["users"][1].update(deptKey="s", deptKeys=["s", "t"])       # 林致远：名单里首选换成销售部，但技术部还在他的部门里
    data["users"][2].update(deptKey="s", deptKeys=["s"])            # 苏婉清：真调到销售部了
    r = _import(admin_client, data)
    assert r["usersMoved"] == ["苏婉清（suwanqing）：工艺组 → 销售部"]
    db.expire_all()
    assert db.scalar(select(AppUser.department).where(AppUser.username == "linzhiyuan")) == "技术部"
    su = db.scalar(select(AppUser).where(AppUser.username == "suwanqing"))
    assert su.department == "销售部"
    assert db.get(Position, su.position_id).department_id == su.department_id      # 职位跟着部门重新对
    assert r["positionsCreated"] == 1 and r["titlesSet"] == 1


def test_matching_people_by_name_and_refusing_to_guess(admin_client, make_user, db):
    make_user("lzy01", display_name="林致远", role="presales")           # 当初手动建的，账号名不是拼音
    make_user("suwanqing", display_name="别人")                           # 账号名被别人占着
    make_user("cust1", display_name="李总", role="customer", kind="Customer")   # 客户账号不参与认人
    r = _import(admin_client, _data())
    assert r["usersExisting"] == ["lzy01（林致远）"]
    assert r["usersNew"] == ["lizong（李总）"]
    assert "「苏婉清」没建也没改：账号名 suwanqing 已经是「别人」在用，姓名和名单里的不一样" in r["problems"]
    db.expire_all()
    lzy = db.scalar(select(AppUser).where(AppUser.username == "lzy01"))
    assert lzy.department == "技术部" and lzy.role.code == "presales" and lzy.must_change_password is False
    assert db.scalar(select(AppUser).where(AppUser.username == "linzhiyuan")) is None
    assert db.scalar(select(Department).where(Department.name == "技术部")).head_user_id == lzy.id


def test_client_cannot_smuggle_dingtalk_ids_or_binds(admin_client, make_user, db):
    make_user("lzy01", display_name="林致远")
    data = _data()
    data["source"] = "dingtalk"
    data["binds"] = {"lzy01": "p2"}
    _import(admin_client, data)
    db.expire_all()
    assert db.scalars(select(AppUser.ding_user_id).where(AppUser.ding_user_id.is_not(None))).all() == []
    assert db.scalars(select(Department.ding_dept_id).where(Department.ding_dept_id.is_not(None))).all() == []


def test_broken_parents_and_loops_do_not_break_the_import(admin_client, db):
    data = {"departments": [{"key": "a", "name": "甲", "parentKey": "b"}, {"key": "b", "name": "乙", "parentKey": "a"},
                            {"key": "x", "name": "丙", "parentKey": "missing"}], "users": []}
    r = _import(admin_client, data)
    assert r["deptsCreated"] == 3
    assert any("成环" in p for p in r["problems"])
    db.expire_all()
    assert db.scalar(select(Department).where(Department.name == "丙")).parent_id is None


def test_import_needs_permission_and_a_password(admin_client, auth_client):
    assert auth_client(role="presales").post("/api/departments/import", json={"data": _data(), "password": PASSWORD}).status_code == 403
    r = admin_client.post("/api/departments/import", json={"data": _data(), "password": "short"})
    assert (r.status_code, r.json()["code"]) == (422, "PASSWORD_TOO_SHORT")


# ── 钉钉导出的「组织架构全览.html」──

def _html():
    data = {
        "meta": {"org": "示例公司"},
        "depts": [
            {"id": "1", "name": "示例公司", "parent": None, "managers": [], "path": "示例公司"},
            {"id": "10", "name": "技术部", "parent": "1", "managers": ["林致远"], "path": "示例公司 / 技术部"},
            {"id": "20", "name": "销售部", "parent": "1", "managers": [], "path": "示例公司 / 销售部"},
        ],
        "persons": {
            "a": {"name": "林致远", "depts": ["20", "10"], "title": "技术总监"},
            "b": {"name": "广州霍桐-章炜 13800001111", "depts": ["20"]},
            "c": {"name": "张伟", "depts": ["20"]},
            "d": {"name": "张维（外聘）", "depts": ["10"]},
            "e": {"name": "测试账号", "depts": ["10"]},
        },
    }
    return "<html><script>\nconst DATA = " + json.dumps(data, ensure_ascii=False) + ";\n</script></html>"


def test_export_file_becomes_an_import_list():
    data, accounts = export_file.convert(_html())
    assert data.company == "示例公司"
    assert [(d.key, d.parent_key, d.head_key) for d in data.departments] == [("1", None, None), ("10", "1", "a"), ("20", "1", None)]
    users = {u.display_name: u for u in data.users}
    assert set(users) == {"林致远", "章炜", "张伟", "张维（外聘）"}                # 手机号、公司前缀去掉；测试账号不要
    assert (users["林致远"].username, users["林致远"].dept_key, users["林致远"].dept_keys, users["林致远"].title) == \
        ("linzhiyuan", "10", ["20", "10"], "技术总监")                              # 当主管的部门优先
    assert [users[n].username for n in ("章炜", "张伟", "张维（外聘）")] == ["zhangwei", "zhangwei2", "zhangwei3"]   # 同音加数字
    assert all(u.avatar is None for u in data.users)                                # 表格导入不动头像
    notes = {a["displayName"]: a["note"] for a in accounts}
    assert notes["章炜"] == "原名「广州霍桐-章炜 13800001111」"
    assert notes["张伟"] == "和别人同音，账号名后面加了 2"
    assert notes["林致远"] == "在 2 个部门，归到「技术部」"
    assert notes["测试账号"] == "测试账号，跳过"


def test_export_file_upload_endpoint(admin_client, db):
    files = {"file": ("组织架构全览.html", _html().encode("utf-8"), "text/html")}
    r = admin_client.post("/api/departments/import-file?dryRun=true", files=files, data={"password": PASSWORD})
    assert r.status_code == 200, r.text
    assert r.json()["dryRun"] is True and r.json()["usersCreated"] == 4 and len(r.json()["accounts"]) == 5
    assert db.scalars(select(Department)).all() == []

    r = admin_client.post("/api/departments/import-file", files=files, data={"password": PASSWORD})
    assert r.json()["usersNew"] == ["linzhiyuan（林致远）", "zhangwei（章炜）", "zhangwei2（张伟）", "zhangwei3（张维（外聘））"]
    db.expire_all()
    assert db.scalar(select(Department).where(Department.name == "技术部")).head_user_id == \
        db.scalar(select(AppUser.id).where(AppUser.username == "linzhiyuan"))

    bad = {"file": ("x.html", b"<html>nothing</html>", "text/html")}
    r = admin_client.post("/api/departments/import-file", files=bad, data={"password": PASSWORD})
    assert (r.status_code, r.json()["code"]) == (422, "ORG_FILE_INVALID")
