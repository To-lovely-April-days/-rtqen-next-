"""和钉钉同步：解析钉钉接口回的内容、名字转账号名、整理成导入名单（照 DingTalkSyncTests.cs 翻的）；
再用假的钉钉把「拉通讯录」和同步接口整个走一遍。人名、编号都是编的。"""
import json
from urllib.parse import parse_qs

import httpx
import pytest

from app.core.errors import ApiError
from app.modules.org import dingtalk, names
from app.modules.org.dingtalk import Dept, DingTalkClient, Org, Person, parse_child_ids, parse_dept, parse_user_page

J = json.loads


def test_部门详情_取名字上级和主管():
    d = parse_dept("100", J('{"dept_id":100,"name":" 技术部 ","parent_id":1,"dept_manager_userid_list":["u9","u3"]}'))
    assert (d.id, d.name, d.parent_id, d.manager_ids) == ("100", "技术部", "1", ["u9", "u3"])


def test_根部门没有上级():
    d = parse_dept("1", J('{"dept_id":1,"name":"示例公司","parent_id":0}'))
    assert d.parent_id is None
    assert d.manager_ids == []


def test_下一级部门的编号():
    ids = parse_child_ids(J('[{"dept_id":37,"name":"市场部","parent_id":1},{"dept_id":"39","name":"财务部","parent_id":1}]'))
    assert ids == ["37", "39"]


def test_一页人员_还有下一页():
    people, nxt = parse_user_page(J("""
        {"has_more":true,"next_cursor":50,"list":[
          {"userid":"u1","name":"林致远","title":"工艺工程师","dept_id_list":[2,3],"leader":false},
          {"userid":"u2","name":"苏婉清","title":"","dept_id_list":[2]},
          {"userid":"","name":"没编号的不要"}]}"""))
    assert nxt == "50"
    assert len(people) == 2
    assert (people[0].user_id, people[0].name, people[0].title, people[0].dept_ids) == ("u1", "林致远", "工艺工程师", ["2", "3"])
    assert people[1].title is None


def test_一页人员_数字布尔写成字符串也认():
    # 钉钉文档里的示例就是这样写的
    people, nxt = parse_user_page(J(
        '{"next_cursor":"10","has_more":"false","list":{"userid":"u1","name":"林致远","title":"技术总监","dept_id_list":"[2,3,4]"}}'))
    assert nxt is None
    assert len(people) == 1 and people[0].dept_ids == ["2", "3", "4"]


def test_钉钉人员带头像():
    people, _ = parse_user_page(J("""
        {"has_more":false,"list":[
          {"userid":"u1","name":"林致远","title":"工艺工程师","dept_id_list":[2],"avatar":"https://static-legacy.dingtalk.com/media/a.jpg"},
          {"userid":"u2","name":"苏婉清","dept_id_list":[2],"avatar":""}]}"""))
    assert people[0].avatar == "https://static-legacy.dingtalk.com/media/a.jpg"
    assert people[1].avatar is None      # 没设头像


def test_名字整理_去手机号和公司前缀_括号留着():
    assert names.display("广州霍桐-林致远 13800001111") == "林致远"
    assert names.display("苏婉清（外聘）") == "苏婉清（外聘）"
    assert names.display("上海霍桐张三138****1111") == "张三"
    assert names.is_test("测试账号1")


def test_账号名_姓名全拼_姓按姓氏读音_括号不算():
    assert names.username("林致远") == "linzhiyuan"
    assert names.username("单晓明") == "shanxiaoming"      # 单作姓读 shan
    assert names.username("苏婉清（外聘）") == "suwanqing"
    assert names.username("Tom 李") == "tomli"
    assert names.username("——") == "user"
    assert len(names.username("欧阳" * 20)) == 30


def test_账号名被占了_后面加数字():
    taken = names.NameSet(["ZhangWei"])
    assert names.free("zhangwei", taken) == "zhangwei2"
    assert names.free("zhangwei", taken) == "zhangwei3"
    assert names.free("chenmo", taken) == "chenmo"


def test_整理成导入名单_主管的部门优先_测试账号不要():
    org = Org(
        [Dept("1", "示例公司", None, []), Dept("10", "技术部", "1", ["u1"]), Dept("20", "销售部", "1", ["u2", "u1"])],
        [Person("u1", "林致远", "技术总监", ["20", "10"]),      # 在两个部门，是技术部排第一的主管
         Person("u2", "苏婉清", None, ["20", "999"]),            # 999 不在部门表里
         Person("u3", "测试账号", None, ["10"])])
    data = dingtalk.to_import(org, None)

    assert data.source == "dingtalk"
    assert data.company == "示例公司"
    assert [d.parent_key for d in data.departments] == [None, "1", "1"]
    assert [d.head_key for d in data.departments] == [None, "u1", "u2"]
    assert [u.key for u in data.users] == ["u1", "u2"]
    lin = data.users[0]
    assert (lin.username, lin.display_name, lin.dept_key, lin.title) == ("linzhiyuan", "林致远", "10", "技术总监")
    assert lin.dept_keys == ["20", "10"]
    assert data.users[1].dept_keys == ["20"]
    assert data.users[1].avatar == ""        # 钉钉里没设头像：清掉，不是「不动」


# ── 假的钉钉 ──

class FakeDingTalk:
    """照钉钉接口的样子回话。depts：编号 → (名字, 上级, 主管们)；people：部门编号 → 人员列表。"""

    def __init__(self, depts, people, *, new_token_works=True, page_size=None):
        self.depts, self.people = depts, people
        self.new_token_works = new_token_works
        self.page_size = page_size
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append(f"{request.method} {url.host}{url.path}")
        if url.host == "api.dingtalk.com":
            body = json.loads(request.content)
            if body != {"appKey": "key", "appSecret": "secret"}:
                return httpx.Response(400, json={"code": "invalidClientIdOrSecret", "message": "无效的 clientId"})
            return httpx.Response(200, json={"accessToken": "new-token", "expireIn": 7200})
        if url.path == "/gettoken":
            return httpx.Response(200, json={"errcode": 0, "access_token": "old-token"})
        token = url.params.get("access_token")
        if token != "old-token" and not (token == "new-token" and self.new_token_works):
            return httpx.Response(200, json={"errcode": 40014, "errmsg": "不合法的 access_token"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        dept = form["dept_id"]
        api = url.path.removeprefix("/topapi/v2/")
        if api == "department/get":
            name, parent, managers = self.depts[dept]
            return httpx.Response(200, json={"errcode": 0, "result": {
                "dept_id": int(dept), "name": name, "parent_id": parent, "dept_manager_userid_list": managers}})
        if api == "department/listsub":
            kids = [{"dept_id": int(k), "name": v[0]} for k, v in self.depts.items() if str(v[1]) == dept]
            return httpx.Response(200, json={"errcode": 0, "result": kids})
        if api == "user/list":
            everyone = self.people.get(dept, [])
            size = self.page_size or int(form["size"])
            start = int(form["cursor"])
            page = everyone[start:start + size]
            more = start + size < len(everyone)
            result = {"has_more": more, "list": page}
            if more:
                result["next_cursor"] = start + size
            return httpx.Response(200, json={"errcode": 0, "result": result})
        return httpx.Response(404, text="not found")


def _company():
    depts = {"1": ("示例公司", 0, []), "10": ("技术部", 1, ["u1"]), "20": ("销售部", 1, ["u2"]), "11": ("工艺组", 10, [])}
    people = {
        "10": [{"userid": "u1", "name": "林致远", "title": "技术总监", "dept_id_list": [10, 20],
                "avatar": "https://static-legacy.dingtalk.com/media/lin.jpg"}],
        "20": [{"userid": "u2", "name": "苏婉清 13800001111", "dept_id_list": [20]},
               {"userid": "u1", "name": "林致远", "title": "技术总监", "dept_id_list": [10, 20]}],
        "11": [{"userid": "u3", "name": "单晓明", "title": "工艺工程师", "dept_id_list": [11]},
               {"userid": "u4", "name": "测试账号", "dept_id_list": [11]}],
    }
    return depts, people


def test_fetch_org_walks_the_tree_and_merges_people_in_several_departments():
    fake = FakeDingTalk(*_company(), page_size=1)
    org = DingTalkClient("key", "secret", transport=httpx.MockTransport(fake)).fetch_org()
    assert [d.id for d in org.depts] == ["1", "10", "20", "11"]
    assert {d.id: d.parent_id for d in org.depts} == {"1": None, "10": "1", "20": "1", "11": "10"}
    by_id = {p.user_id: p for p in org.people}
    assert set(by_id) == {"u1", "u2", "u3", "u4"}
    assert by_id["u1"].dept_ids == ["10", "20"]
    assert "GET oapi.dingtalk.com/gettoken" not in fake.calls       # 新版凭证能用就不走老办法


def test_falls_back_to_the_legacy_token_when_the_new_one_is_refused():
    fake = FakeDingTalk(*_company(), new_token_works=False)
    org = DingTalkClient("key", "secret", transport=httpx.MockTransport(fake)).fetch_org()
    assert len(org.depts) == 4
    assert "GET oapi.dingtalk.com/gettoken" in fake.calls


def test_dingtalk_errors_are_told_in_plain_words():
    with pytest.raises(ApiError) as e:
        DingTalkClient("", "").fetch_org()
    assert e.value.code == "DINGTALK_NOT_CONFIGURED"

    with pytest.raises(ApiError) as e:
        DingTalkClient("key", "wrong", transport=httpx.MockTransport(FakeDingTalk(*_company()))).fetch_org()
    assert e.value.code == "DINGTALK_AUTH"
    assert "无效的 clientId" in e.value.message
    assert "wrong" not in e.value.message                 # 密钥不出现在报错里

    def down(request):
        raise httpx.ConnectError("连不上")

    with pytest.raises(ApiError) as e:
        DingTalkClient("key", "secret", transport=httpx.MockTransport(down)).fetch_org()
    assert e.value.code == "DINGTALK_UNREACHABLE"

    def no_permission(request):
        if request.url.host == "api.dingtalk.com":
            return httpx.Response(200, json={"accessToken": "t"})
        if request.url.path == "/gettoken":
            return httpx.Response(200, json={"errcode": 0, "access_token": "t"})
        return httpx.Response(200, json={"errcode": 60011, "errmsg": "没有调用该接口的权限"})

    with pytest.raises(ApiError) as e:
        DingTalkClient("key", "secret", transport=httpx.MockTransport(no_permission)).fetch_org()
    assert e.value.code == "DINGTALK_ERROR"
    assert "60011" in e.value.message and "没有调用该接口的权限" in e.value.message


def _use(fake):
    dingtalk.set_client_factory(lambda: DingTalkClient("key", "secret", transport=httpx.MockTransport(fake)))


def test_sync_endpoint_previews_then_creates_and_can_run_again(admin_client, db):
    from sqlalchemy import select

    from app.modules.accounts.models import AppUser, Department, Position

    depts, people = _company()
    _use(FakeDingTalk(depts, people))

    preview = admin_client.post("/api/departments/sync-dingtalk?dryRun=true", json={"password": "htlab1208"})
    assert preview.status_code == 200, preview.text
    r = preview.json()
    assert r["dryRun"] is True and r["deptsCreated"] == 4 and r["usersCreated"] == 3
    assert db.scalars(select(Department)).all() == []          # 预览不落库
    assert db.scalar(select(AppUser).where(AppUser.username == "linzhiyuan")) is None

    done = admin_client.post("/api/departments/sync-dingtalk", json={"password": "htlab1208"}).json()
    assert done["dryRun"] is False
    assert done["usersNew"] == ["linzhiyuan（林致远）", "suwanqing（苏婉清）", "shanxiaoming（单晓明）"]
    assert done["headsSet"] == 2 and done["positionsCreated"] == 2 and done["avatarsSet"] == 1
    assert done["roleName"] == "员工" and done["roleCreated"] is True
    db.expire_all()
    lin = db.scalar(select(AppUser).where(AppUser.username == "linzhiyuan"))
    tech = db.scalar(select(Department).where(Department.name == "技术部"))
    assert lin.ding_user_id == "u1" and lin.department_id == tech.id and lin.department == "技术部"   # 当主管的部门优先
    assert lin.must_change_password is True and lin.role.code == "staff"
    assert lin.avatar_url == "https://static-legacy.dingtalk.com/media/lin.jpg"
    assert tech.ding_dept_id == "10" and tech.head_user_id == lin.id
    assert db.get(Position, lin.position_id).name == "技术总监"
    assert db.scalar(select(Department).where(Department.name == "工艺组")).parent_id == tech.id

    # 服务器上存着他的头像（有人看过）
    from app.modules.org import avatars, env
    saved = env.files_root() / "avatars" / avatars.avatar_token(lin.id, lin.avatar_url)
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"\xff\xd8\xff")

    # 钉钉里改了：技术部改名、苏婉清调到技术部、林致远清了头像。再同步一次：按钉钉编号认，不重复建
    depts["10"] = ("研发部", 1, ["u1"])
    people["20"] = [people["20"][1]]
    people["10"] = [{"userid": "u1", "name": "林致远", "title": "技术总监", "dept_id_list": [10, 20], "avatar": ""},
                    {"userid": "u2", "name": "苏婉清 13800001111", "dept_id_list": [10]}]
    again = admin_client.post("/api/departments/sync-dingtalk", json={"password": "htlab1208"}).json()
    assert again["deptsCreated"] == 0 and again["usersCreated"] == 0
    assert again["deptChanges"] == ["部门改名：技术部 → 研发部"]
    assert again["usersMoved"] == ["苏婉清（suwanqing）：销售部 → 研发部"]
    assert again["avatarsSet"] == 1
    assert again["notInSource"] == ["admin（系统管理员）"]    # 钉钉里没有的账号只列出来
    db.expire_all()
    lin = db.scalar(select(AppUser).where(AppUser.username == "linzhiyuan"))
    assert lin.avatar_url is None and lin.department == "研发部"
    assert not saved.exists()            # 头像清了，存着的旧图跟着删


def test_sync_same_names_wait_for_a_manual_bind(admin_client, make_user, db):
    from sqlalchemy import select

    from app.modules.accounts.models import AppUser

    make_user("chenmo", display_name="陈默", role="presales")
    make_user("chenmo2", display_name="陈默", role="aftersales")
    depts = {"1": ("示例公司", 0, [])}
    people = {"1": [{"userid": "d1", "name": "陈默", "dept_id_list": [1]},
                    {"userid": "d2", "name": "陈默", "dept_id_list": [1]}]}
    _use(FakeDingTalk(depts, people))

    r = admin_client.post("/api/departments/sync-dingtalk", json={"password": "htlab1208"}).json()
    assert r["usersCreated"] == 0
    assert len(r["problems"]) == 2 and all("分不清谁是谁" in p for p in r["problems"])

    r = admin_client.post("/api/departments/sync-dingtalk",
                          json={"password": "htlab1208", "binds": {"chenmo": "d2", "chenmo2": "d1", "nobody": "d1"}}).json()
    assert r["usersCreated"] == 0
    assert r["problems"] == ["指定「nobody = d1」没处理：系统里没有 nobody 这个员工账号"]
    db.expire_all()
    assert db.scalar(select(AppUser).where(AppUser.username == "chenmo")).ding_user_id == "d2"
    assert db.scalar(select(AppUser).where(AppUser.username == "chenmo2")).role.code == "aftersales"   # 角色不动


def test_sync_new_colleague_with_a_taken_name_gets_a_number(admin_client, make_user, db):
    make_user("zhangwei", display_name="张伟")
    _use(FakeDingTalk({"1": ("示例公司", 0, [])}, {"1": [{"userid": "d9", "name": "张维", "dept_id_list": [1]}]}))
    r = admin_client.post("/api/departments/sync-dingtalk", json={"password": "htlab1208"}).json()
    assert r["usersNew"] == ["zhangwei2（张维）"]
    assert r["notInSource"] == ["admin（系统管理员）", "zhangwei（张伟）"]   # 系统里有、钉钉里没有的：只列出来，不停用


def test_sync_needs_permission_config_and_a_real_password(admin_client, auth_client):
    assert auth_client(role="presales").post("/api/departments/sync-dingtalk", json={"password": "htlab1208"}).status_code == 403
    r = admin_client.post("/api/departments/sync-dingtalk", json={"password": "htlab1208"})
    assert r.status_code == 422 and r.json()["code"] == "DINGTALK_NOT_CONFIGURED"
    r = admin_client.post("/api/departments/sync-dingtalk", json={"password": "short"})
    assert r.status_code == 422 and r.json()["code"] == "PASSWORD_TOO_SHORT"
