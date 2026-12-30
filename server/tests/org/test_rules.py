"""注册交给谁审、填的对不对、口令够不够、只开资料夹（照 SignupTests.cs、PasswordRulesTests.cs 翻的）。"""
import uuid

import pytest

from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.accounts.permissions import RoleCodes, UserKind
from app.modules.org import rules
from app.modules.org.tree import Node

WANG, LI = uuid.uuid4(), uuid.uuid4()
COMPANY, SALES, PRESALE, BUY = (uuid.uuid4() for _ in range(4))
# 公司（李总）→ 销售部（王建国）→ 售前组（没设主管）；采购部没设主管、挂在公司下
NODES = [Node(COMPANY, None, LI, "公司"), Node(SALES, COMPANY, WANG, "销售部"),
         Node(PRESALE, SALES, None, "售前组"), Node(BUY, COMPANY, None, "采购部")]


def test_非管理岗交部门主管_没主管往上找():
    assert rules.approver_for(NODES, False, PRESALE).id == SALES    # 售前组没主管，交销售部王建国
    assert rules.approver_for(NODES, False, SALES).id == SALES
    assert rules.approver_for(NODES, False, BUY).id == COMPANY      # 采购部没主管，往上到公司


def test_管理岗交系统管理员():
    assert rules.approver_for(NODES, True, SALES) is None


def test_一路都没主管的交系统管理员():
    assert rules.approver_for([Node(BUY, None, None, "采购部")], False, BUY) is None


def test_主管能审本部门和下级的非管理岗():
    assert rules.head_can_review(NODES, WANG, False, PRESALE)
    assert rules.head_can_review(NODES, WANG, False, SALES)
    assert not rules.head_can_review(NODES, WANG, True, SALES)     # 管理岗不归主管
    assert not rules.head_can_review(NODES, WANG, False, BUY)      # 别的部门
    assert rules.head_can_review(NODES, LI, False, BUY)            # 上级主管兜底


@pytest.mark.parametrize("name,user,pwd,no,problem", [
    ("张伟", "zhangwei", "12345678", None, None),
    ("", "zhangwei", "12345678", None, "姓名要填"),
    ("张" * 21, "zhangwei", "12345678", None, "姓名最多 20 个字"),
    ("张伟", "zw", "12345678", None, "账号用 3–32 位字母、数字或 _ . -"),
    ("张伟", "张伟", "12345678", None, "账号用 3–32 位字母、数字或 _ . -"),
    ("张伟", "zhangwei", "1234567", None, "口令至少 8 位"),
    ("张伟", "zhangwei", "1" * 129, None, "口令太长了"),
    ("张伟", "zhangwei", "12345678", "9" * 33, "工号最多 32 位"),
])
def test_注册填的对不对(name, user, pwd, no, problem):
    assert rules.signup_problem(name, user, pwd, no) == problem


def test_只开资料夹_员工只留上传和后台权限():
    assert rules.drive_only_applies(True, RoleCodes.PRESALES, UserKind.EMPLOYEE)
    assert not rules.drive_only_applies(False, RoleCodes.PRESALES, UserKind.EMPLOYEE)
    assert not rules.drive_only_applies(True, RoleCodes.ADMIN, UserKind.EMPLOYEE)
    assert not rules.drive_only_applies(True, RoleCodes.CUSTOMER, UserKind.CUSTOMER)
    kept = rules.drive_only_filter([P.QA_INTERNAL, P.CORPUS_UPLOAD, P.PROJECT_SEARCH, P.CORPUS_MANAGE])
    assert kept == [P.CORPUS_UPLOAD, P.CORPUS_MANAGE]


@pytest.mark.parametrize("pwd,old,user,problem", [
    ("abc12345", "htlab1208", "zhangwei", None),
    ("abc1234", "htlab1208", "zhangwei", "新口令至少 8 位"),
    ("abcdefgh", "htlab1208", "zhangwei", "新口令要有字母也要有数字"),
    ("12345678", "htlab1208", "zhangwei", "新口令要有字母也要有数字"),
    ("htlab1208", "htlab1208", "zhangwei", "新口令不能和原来的一样"),
    ("zhangwei2026", "htlab1208", "zhangwei", "新口令里不要带账号名"),
])
def test_新口令(pwd, old, user, problem):
    assert rules.password_problem(pwd, old, user) == problem
