"""左边那棵树（我、我能看的人、交给谁审）、分享到我这儿的、选部门用的部门树。"""
from __future__ import annotations

from tests.documents.conftest import approve
from tests.drive.conftest import put


def test_people_for_staff_head_and_admin(org, admin_client, auth_client, make_user):
    a, b, c, boss, loner = org["a"], org["b"], org["c"], org["boss"], org["loner"]
    make_user("gone", role="presales", department_id=org["tech"], is_active=False)
    auth_client(role="customer", kind="Customer", username="kehu")
    put(a, "一.txt", visibility="Department")
    put(a, "二.txt", visibility="Department")
    put(a, "没分享.txt")                              # 不用审，不算待审
    trashed = put(a, "三.txt", visibility="Department")["id"]
    a.delete(f"/api/drive/files/{trashed}")
    put(b, "乙.txt", visibility="Company")

    # 普通员工：只有自己；交给部门主管审
    p = a.get("/api/drive/people").json()
    assert set(p) == {"me", "myDept", "autoApprove", "approverName", "canReview", "groups", "myDeptId"}
    assert p["me"] == {"id": str(a.user.id), "name": a.user.display_name, "pending": 2}      # 删掉的不算待审
    assert (p["myDept"], p["myDeptId"], p["autoApprove"], p["canReview"], p["groups"]) == (
        "技术部", str(org["tech"]), False, False, [])
    assert p["approverName"] == boss.user.display_name
    # 没部门的：交系统管理员（名字是空的）
    lp = loner.get("/api/drive/people").json()
    assert (lp["myDept"], lp["myDeptId"], lp["approverName"], lp["autoApprove"]) == (None, None, None, False)

    # 主管：看得到本部门在职的人，每人带待审份数；自己传的不用审
    bp = boss.get("/api/drive/people").json()
    assert (bp["autoApprove"], bp["approverName"], bp["canReview"]) == (True, None, True)
    assert [g["deptName"] for g in bp["groups"]] == ["技术部"] and bp["groups"][0]["deptId"] == str(org["tech"])
    got = {x["id"]: x["pending"] for x in bp["groups"][0]["people"]}
    assert got == {str(a.user.id): 2, str(b.user.id): 1}
    assert [x["name"] for x in bp["groups"][0]["people"]] == sorted(x["name"] for x in bp["groups"][0]["people"])

    # 资料管理员：全公司在职的员工（不含自己、不含客户），没部门的归「未分部门」排最后
    ap = admin_client.get("/api/drive/people").json()
    assert ap["canReview"] is True
    by_dept = {g["deptName"]: {x["id"] for x in g["people"]} for g in ap["groups"]}
    assert by_dept["技术部"] == {str(boss.user.id), str(a.user.id), str(b.user.id)}
    assert by_dept["华东组"] == {str(c.user.id)}
    assert str(loner.user.id) in by_dept["未分部门"]
    assert ap["groups"][-1]["deptName"] == "未分部门" and ap["groups"][-1]["deptId"] is None
    everyone = set().union(*by_dept.values())
    assert str(admin_client.profile["id"]) not in everyone
    assert len(everyone) == 5


def test_departments_tree_with_member_counts(org, make_user):
    make_user("gone", role="presales", department_id=org["east"], is_active=False)
    rows = org["a"].get("/api/drive/departments").json()
    by_name = {r["name"]: r for r in rows}
    assert set(by_name) == {"技术部", "销售中心", "华东组"}
    assert set(rows[0]) == {"id", "name", "parentId", "members"}
    assert (by_name["技术部"]["members"], by_name["销售中心"]["members"], by_name["华东组"]["members"]) == (3, 0, 1)
    assert by_name["华东组"]["parentId"] == str(org["sales"]) and by_name["技术部"]["parentId"] is None


def test_shared_with_me(org, admin_client):
    a, b, c, boss, loner = org["a"], org["b"], org["c"], org["boss"], org["loner"]
    owner_only = put(a, "没分享.txt")["id"]
    dept = put(a, "本部门.txt", visibility="Department")["id"]
    to_sales = put(a, "给销售.txt", visibility="Departments", shareDeptIds=[str(org["sales"])])["id"]
    to_tech = put(a, "给技术.txt", visibility="Departments", shareDeptIds=[str(org["tech"])])["id"]
    company = put(a, "全公司.txt", visibility="Company")["id"]
    pending = put(a, "没审的.txt", visibility="Company")["id"]
    trashed = put(a, "删了的.txt", visibility="Company")["id"]
    assert approve(admin_client, dept, to_sales, to_tech, company, trashed) == 5
    a.delete(f"/api/drive/files/{trashed}")

    def ids(client, **params):
        r = client.get("/api/drive/shared", params=params)
        assert r.status_code == 200, r.text
        return {x["id"] for x in r.json()}

    assert ids(b, kind="all") == {dept, to_tech, company}                     # 同部门同事
    assert ids(c) == {to_sales, company}                                      # 华东组在销售中心下面
    assert ids(loner) == {company}
    assert ids(boss) == {dept, to_sales, to_tech, company}                    # 主管看得到下面的人分享的
    assert owner_only not in ids(a)
    # 自己分享出去的也在里面；只分享给别的部门的不算「分享到我这儿」
    assert ids(a) == {dept, to_tech, company}
    assert pending not in ids(admin_client) and trashed not in ids(admin_client)
    # 分类、按名字或分享人找
    assert ids(b, kind="company") == {company} and ids(b, kind="dept") == {dept, to_tech}
    assert ids(b, q="本部") == {dept} and ids(b, q=a.user.display_name.upper()) == {dept, to_tech, company}
    assert ids(b, q="没有这个") == set()

    row = next(x for x in c.get("/api/drive/shared").json() if x["id"] == to_sales)
    assert set(row) == {"id", "fileName", "fileSize", "docCategory", "sharerId", "sharerName", "sharerDept",
                        "visibility", "shareDepts", "sharedAt", "reviewerName", "reviewedAt", "parseStatus"}
    assert (row["sharerId"], row["sharerName"], row["visibility"]) == (str(a.user.id), a.user.display_name, "Departments")
    assert row["shareDepts"] == [{"id": str(org["sales"]), "name": "销售中心"}]
    assert row["reviewerName"] == admin_client.profile["displayName"] and row["sharedAt"] == row["reviewedAt"]
    assert next(x for x in c.get("/api/drive/shared").json() if x["id"] == company)["shareDepts"] == []

    # 改了范围：按改的时间算分享时间，排到最前面；撤回分享就不在了
    assert a.patch(f"/api/drive/files/{dept}", json={"visibility": "Company"}).status_code == 204
    top = c.get("/api/drive/shared").json()[0]
    assert top["id"] == dept and top["sharedAt"] > top["reviewedAt"]
    assert a.patch(f"/api/drive/files/{dept}", json={"visibility": "Owner"}).status_code == 204
    assert dept not in ids(c) and dept not in ids(b)


def test_shared_respects_classification_and_company(org, admin_client, auth_client, other_company):
    a = org["a"]
    secret = put(a, "机密.txt", visibility="Company", classification="Confidential")["id"]
    plain = put(a, "内部.txt", visibility="Company")["id"]
    assert approve(admin_client, secret, plain) == 2
    low = auth_client(permissions=["corpus.upload", "qa.internal"], classifications=["Internal", "Public"], username="low")
    assert {x["id"] for x in low.get("/api/drive/shared").json()} == {plain}
    outsider = auth_client(role="presales", username="outsider", company_id=other_company["id"])
    assert outsider.get("/api/drive/shared").json() == []
