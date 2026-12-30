"""谁审谁（照 OrgTreeTests.cs 翻的）。"""
import uuid

from app.modules.org.tree import Node, approver_dept_for, is_head, scope_of, similar_names, would_cycle

BOSS, PRE_HEAD, EAST_HEAD, STAFF = (uuid.uuid4() for _ in range(4))
SALES, PRE, EAST, SOUTH, LONE = (uuid.uuid4() for _ in range(5))

# 销售中心(BOSS) → 售前部(PRE_HEAD) → 华东组(EAST_HEAD) / 华南组(无主管)；另有一个没主管的孤立部门
TREE = [
    Node(SALES, None, BOSS, "销售中心"),
    Node(PRE, SALES, PRE_HEAD, "售前部"),
    Node(EAST, PRE, EAST_HEAD, "华东组"),
    Node(SOUTH, PRE, None, "华南组"),
    Node(LONE, None, None, "综合部"),
]


def test_approver_is_the_nearest_head_up_the_tree():
    assert approver_dept_for(TREE, EAST, STAFF).id == EAST
    assert approver_dept_for(TREE, SOUTH, STAFF).id == PRE      # 华南组没主管 → 售前部主管
    assert approver_dept_for(TREE, LONE, STAFF) is None          # 一路没主管 → 交系统管理员
    assert approver_dept_for(TREE, None, STAFF) is None          # 没分部门


def test_a_heads_own_items_go_to_the_head_above():
    assert is_head(TREE, EAST_HEAD)
    assert approver_dept_for(TREE, EAST, EAST_HEAD).id == PRE


def test_scope_covers_headed_departments_and_everything_below():
    assert scope_of(TREE, PRE_HEAD) == {PRE, EAST, SOUTH}
    assert scope_of(TREE, EAST_HEAD) == {EAST}
    assert scope_of(TREE, STAFF) == set()


def test_detects_cycles_when_moving_departments():
    assert would_cycle(TREE, PRE, EAST)       # 售前部挂到自己的下级华东组下
    assert would_cycle(TREE, PRE, PRE)
    assert not would_cycle(TREE, SOUTH, LONE)
    assert not would_cycle(TREE, EAST, None)


def test_a_broken_tree_with_a_loop_does_not_hang():
    a, b = uuid.uuid4(), uuid.uuid4()
    loop = [Node(a, b, None, "甲"), Node(b, a, STAFF, "乙")]
    assert scope_of(loop, STAFF) == {a, b}
    assert approver_dept_for(loop, a, STAFF) is None
    assert not would_cycle(loop, uuid.uuid4(), a)


def test_finds_similar_customer_names():
    names = ["某新材料有限公司", "华东理工大学", "滨化集团"]
    assert "某新材料有限公司" in similar_names("某新材料科技有限公司", names)
    assert "滨化集团" in similar_names("滨化股份有限公司", names)
    assert similar_names("扬子石化", names) == []
