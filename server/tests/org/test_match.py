"""同步组织架构时认人（照 OrgMatchTests.cs 翻的）。名字都是编的。"""
import uuid

from app.modules.org.match import CONFLICT, NEW, SAME, SAME_BY_NAME, Existing, Incoming, match

A, B = uuid.uuid4(), uuid.uuid4()


def test_账号名和姓名都一样_认作同一个人():
    r = match([Incoming("p1", "linzhiyuan", "林致远")], [Existing(A, "LinZhiyuan", " 林致远 ")])
    assert (r[0].kind, r[0].user_id) == (SAME, A)


def test_系统里没有这个人_新建():
    r = match([Incoming("p1", "suwanqing", "苏婉清")], [Existing(A, "linzhiyuan", "林致远")])
    assert (r[0].kind, r[0].user_id) == (NEW, None)


def test_当初手动建的账号名不是拼音_按姓名认_不再建一个():
    r = match([Incoming("p1", "linzhiyuan", "林致远")], [Existing(A, "lzy01", "林致远")])
    assert (r[0].kind, r[0].user_id) == (SAME_BY_NAME, A)


def test_同音的人顺序换了_各认各的_不串号():
    # 系统里：zhangwei 是章炜（先来的）。这次名单里新来的张伟排到了前面，拿走了 zhangwei，章炜成了 zhangwei2
    r = match([Incoming("new", "zhangwei", "张伟"), Incoming("old", "zhangwei2", "章炜")],
              [Existing(A, "zhangwei", "章炜")])
    assert r[0].kind == CONFLICT            # 新来的：账号名被占着，交给人处理，不去动章炜的账号
    assert (r[1].kind, r[1].user_id) == (SAME_BY_NAME, A)   # 章炜还是原来那个账号


def test_账号名一样姓名不一样_不动():
    r = match([Incoming("p1", "zhangwei", "张伟")], [Existing(A, "zhangwei", "章炜")])
    assert (r[0].kind, r[0].user_id) == (CONFLICT, None)


def test_重名分不清_不动():
    r = match([Incoming("p1", "chenmo3", "陈默")], [Existing(A, "chenmo", "陈默"), Existing(B, "chenmo2", "陈默")])
    assert r[0].kind == CONFLICT


def test_重名但账号名都对得上_各认各的():
    r = match([Incoming("p1", "chenmo", "陈默"), Incoming("p2", "chenmo2", "陈默")],
              [Existing(A, "chenmo", "陈默"), Existing(B, "chenmo2", "陈默")])
    assert (r[0].kind, r[0].user_id) == (SAME, A)
    assert (r[1].kind, r[1].user_id) == (SAME, B)


def test_名单里两个人账号名一样_第二个不建():
    r = match([Incoming("p1", "liyang", "李阳"), Incoming("p2", "LiYang", "黎洋")], [])
    assert [x.kind for x in r] == [NEW, CONFLICT]
    assert "两个人的账号名" in r[1].why


# ── 接口同步：账号名是按姓名现算的（都不带数字）──

def test_接口同步_同音的人各认各的账号():
    # 两个人现算出来都是 zhangwei；系统里 zhangwei 是张伟，zhangwei2 是章炜
    r = match([Incoming("d1", "zhangwei", "章炜"), Incoming("d2", "zhangwei", "张伟")],
              [Existing(A, "zhangwei", "张伟"), Existing(B, "zhangwei2", "章炜")], guessed=True)
    assert (r[0].kind, r[0].user_id) == (SAME_BY_NAME, B)
    assert (r[1].kind, r[1].user_id) == (SAME, A)


def test_接口同步_新同事和别人同音_照样新建():
    r = match([Incoming("d1", "zhangwei", "张维")], [Existing(A, "zhangwei", "张伟")], guessed=True)
    assert r[0].kind == NEW                 # 账号名另外挑（zhangwei2），不算冲突


def test_接口同步_重名的不自动认_等人指定():
    r = match([Incoming("d1", "chenmo", "陈默"), Incoming("d2", "chenmo", "陈默")],
              [Existing(A, "chenmo", "陈默"), Existing(B, "chenmo2", "陈默")], guessed=True)
    assert all(x.kind == CONFLICT for x in r)
    assert "chenmo2" in r[0].why


def test_接口同步_两个重名的新同事_都新建():
    r = match([Incoming("d1", "chenmo", "陈默"), Incoming("d2", "chenmo", "陈默")], [], guessed=True)
    assert all(x.kind == NEW for x in r)


def test_一个已有账号只会认给一个人():
    r = match([Incoming("p1", "linzhiyuan", "林致远"), Incoming("p2", "linzhiyuan2", "林致远")],
              [Existing(A, "linzhiyuan", "林致远")])
    assert r[0].kind == SAME
    assert r[1].kind == NEW                 # 第二个同名的是新人，账号名没被占，新建
