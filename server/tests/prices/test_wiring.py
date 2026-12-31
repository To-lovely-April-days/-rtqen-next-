"""价格库接到后台首页、首页上的那两处（app/modules/prices/wiring.py）。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.core import db as core_db
from app.core.db import utcnow
from app.modules.admin_home import service as admin_home
from app.modules.home import service as home
from app.modules.prices import wiring
from app.modules.prices.models import PriceTable, PriceVersion
from tests.prices.conftest import BASIC, import_table, xlsx

CN = timezone(timedelta(hours=8))


def me_of(db, user):
    from app.core.deps import build_current_user
    return build_current_user(db, user.id, check_session=False)


@pytest.fixture()
def wired():
    saved = list(home._candidate_providers)
    wiring.wire()
    wiring.wire()                                        # 能反复调，不会登记两遍
    assert home._candidate_providers.count(wiring.home_candidates) == 1
    yield
    admin_home.register_price_overview(None)
    home._candidate_providers[:] = saved


def test_admin_home_gets_real_price_numbers(wired, auth_client, db):
    c = auth_client(permissions=["price.manage", "price.view"])
    old = date.today() - timedelta(days=400)
    import_table(c, xlsx({"Sheet1": BASIC}), version_date=old.isoformat())
    import_table(c, xlsx({"Sheet1": [BASIC[0], ["哈氏合金管", "φ12", "乙合金", "米", 300, ""]]}), "合金.xlsx",
                 table_name="合金表", version_date=date.today().isoformat())
    r = c.get("/api/admin-home/prices").json()
    assert r["items"] == 5 and r["suppliers"] == 3
    assert r["staleCount"] == 4 and r["stale"][0]["date"] == old.isoformat() and r["stale"][0]["months"] >= 12
    assert set(r["stale"][0]) == {"name", "spec", "group", "supplier", "date", "months"}
    assert [x["file"] for x in r["recent"]] == ["合金.xlsx", "原材料单价表.xlsx"]
    assert r["recent"][0]["table"] == "合金表" and r["recent"][0]["items"] == 1
    assert set(r["recent"][0]) == {"file", "table", "date", "uploadedAt", "items"}
    assert (r["uploadsThisMonth"], r["itemsThisMonth"]) == (2, 5)
    assert r["lookupsThisMonth"] == 0                    # 这一项还是后台首页自己数的
    # 别的公司的价格表不算
    other = auth_client(permissions=["price.manage"])
    with core_db.session_scope() as s:
        from app.modules.accounts.models import AppUser, Company

        co = Company(code="OT", name="别的公司", short_name="别家")
        s.add(co)
        s.flush()
        s.get(AppUser, other.user.id).company_id = co.id
    assert other.get("/api/admin-home/prices").json()["items"] == 0


def test_home_candidates_for_price_changes_and_stale_tables(wired, auth_client, db):
    c = auth_client(permissions=["price.manage", "price.view", "qa.internal"])
    tid = import_table(c, xlsx({"Sheet1": BASIC}), version_date="2026-06-01")
    newer = [BASIC[0], ["316L 管", "φ25×2", "甲钢管", "米", 28.71, ""], ["316L 棒", "Ф8", "甲钢管", "kg", "36-40", ""],
             ["C276 板", "δ12", "乙合金", "kg", 389.5, ""]]
    import_table(c, xlsx({"Sheet1": newer}), table_id=tid, version_date="2026-12-20")
    me = me_of(db, c.user)
    now = datetime.now(CN)
    got = wiring.home_candidates(db, me, [], now)
    assert [(x.id, x.kind) for x in got] == [("P1", "price")]
    p = got[0]
    assert p.badge == "+10%" and p.tone == "up" and p.title == "316L 管 φ25×2 涨价了"
    assert "上涨 1 项、下降 1 项" in p.facts and "（甲钢管） 从 26.1 到 28.71（+10%）" in p.facts and "12月20日" in p.facts
    # 他最近问过的物料优先说
    hit = wiring.home_candidates(db, me, ["C276 板 最近什么价"], now)[0]
    assert hit.badge == "-5%" and hit.tone == "ok" and hit.title == "C276 板 δ12 降价了" and hit.facts.endswith("这个物料他最近问过或在跟")
    # 很久没更新的表：只给管价格的人
    with core_db.session_scope() as s:
        t = PriceTable(company_id=c.user.company_id, name="老表")
        s.add(t)
        s.flush()
        v = PriceVersion(table_id=t.id, file_name="老表.xlsx", file_key="k", version_date=date(now.year - 2, now.month, 1),
                         uploaded_by_id=c.user.id, uploaded_by_name="x", uploaded_at=utcnow() - timedelta(days=700),
                         diff=json.dumps({"up": 0, "down": 0}))
        s.add(v)
        s.flush()
        t.current_version_id = v.id
    got = wiring.home_candidates(db, me, [], now)
    assert [(x.id, x.kind, x.badge) for x in got] == [("P1", "price", "+10%"), ("P2", "stale", "24 个月")]
    assert got[1].title == "《老表》该更新了" and f"{now.year - 2}年{now.month}月" in got[1].detail
    viewer = me_of(db, auth_client(permissions=["price.view"]).user)
    assert [x.kind for x in wiring.home_candidates(db, viewer, [], now)] == ["price"]
    assert wiring.home_candidates(db, me_of(db, auth_client(permissions=["qa.internal"]).user), [], now) == []
    # 经首页那块的总入口也拿得到
    assert "price" in [x.kind for x in home.candidates(db, me, [], now)]


def test_startup_hook_registers_both(app):
    from fastapi.testclient import TestClient

    admin_home.register_price_overview(None)
    with TestClient(app):
        assert admin_home._price_overview is wiring.admin_overview
        assert wiring.home_candidates in home._candidate_providers


def test_price_age_uses_beijing_day(monkeypatch):
    """北京已经是 1 日、UTC 还是上月最后一天：价格的月龄按北京的日子算。"""
    from datetime import date, datetime, timezone

    from app.core import beijing
    from app.modules.prices import service

    monkeypatch.setattr(service, "beijing_now",
                        lambda: beijing.to_beijing(datetime(2026, 12, 31, 16, 5, tzinfo=timezone.utc)))
    assert service.age_months(date(2026, 1, 1)) == 12
