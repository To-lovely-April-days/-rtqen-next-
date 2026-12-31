"""桌面客户端：登录换钥匙、通道把关、对暗号、后台管钥匙。

老系统这块没有单独的测试，这里按老代码（RemoteController / RemoteKeyService / RemoteGateMiddleware / LoginThrottle）
的规矩一条条写的。地址和字段名对着 Go 客户端（client/cmd/rtqen/enroll.go、client/internal/lan/lan.go）核过。
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.modules.remote import gate, service
from app.modules.remote.models import RemoteKey
from app.modules.remote.router import normalize_lan_url
from app.modules.remote.throttle import LoginThrottle, throttle
from tests.conftest import DEFAULT_PASSWORD

DOOR = "10.8.0.250"
CONF = "[Interface]\nPrivateKey = {n}\nAddress = 10.8.0.{n}/24\n\n[Peer]\nPublicKey = x\n"


def keys_file(n: int = 4, doors: int = 1) -> dict:
    return {
        "doors": [{"name": f"rtqen-door-{i}", "address": f"10.8.0.{250 + i}"} for i in range(doors)],
        "keys": [{"name": f"rtqen-pool-{i:03d}", "address": f"10.8.0.{10 + i}", "conf": CONF.format(n=10 + i)}
                 for i in range(1, n + 1)],
    }


@pytest.fixture(autouse=True)
def _clean():
    throttle.reset()
    service.gate_cache.clear()
    yield
    throttle.reset()
    service.gate_cache.clear()


@pytest.fixture()
def gated(app):
    """套上通道把关的应用（建应用时就由这块的 middleware.py 加好了）。"""
    return app


@pytest.fixture()
def imported(admin_client):
    r = admin_client.post("/api/ops/remote-keys/import", json=keys_file())
    assert r.status_code == 200 and r.json() == {"doors": 1, "keys": 4, "skipped": 0}
    return admin_client


def frm(app, ip: str | None) -> TestClient:
    """从这个地址来的客户端：和 nginx 转过来的一样，核过的来访地址、X-Real-IP 都是它。None = 认不出地址的。"""
    return TestClient(app, client=(ip, 50000), headers={"X-Real-IP": ip}) if ip else TestClient(app)


def enroll(app, username="zhang", password=DEFAULT_PASSWORD, device="dev-1", ip=DOOR, **extra):
    c = frm(app, ip)
    body = {"username": username, "password": password, "terminalId": f"t-{device}", "terminalName": "张三的电脑（Mac）",
            "deviceId": device, "deviceName": "张三的电脑（Mac）", **extra}
    return c.post("/api/remote/enroll", json=body)


# ── 登录换钥匙 ──────────────────────────────────────────────

def test_enroll_gives_token_profile_and_a_key(gated, imported, make_user, audit_rows):
    make_user("zhang")
    r = enroll(gated)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"token", "profile", "supersededOther", "conf"}       # Go 客户端读的就是这四样
    assert body["token"] and body["profile"]["username"] == "zhang" and body["supersededOther"] is False
    assert "[Interface]" in body["conf"] and "PrivateKey = 11" in body["conf"]   # 按名字排，先发 001
    (row,) = audit_rows("remote.key.issue")
    assert row.username == "zhang" and row.ip == DOOR and row.detail["deviceId"] == "dev-1"
    assert audit_rows("auth.login")[-1].ip == DOOR
    # 同一台电脑再来，拿回的还是原来那把
    again = enroll(gated)
    assert again.json()["conf"] == body["conf"] and len(audit_rows("remote.key.issue")) == 1
    # 发出去以后这把钥匙的通道地址就不拦了，带着令牌能进系统
    me = frm(gated, "10.8.0.11").get("/api/auth/me", headers={
        "Authorization": f"Bearer {again.json()['token']}", "X-Terminal-Id": "t-dev-1"})
    assert me.status_code == 200


def test_enroll_only_from_the_doorbell_address(gated, imported, make_user):
    make_user("zhang")
    for ip in (None, "192.168.1.9", "10.8.0.11"):
        r = enroll(gated, ip=ip)
        # 10.8.0.11 是还没发出去的钥匙：通道把关先一步拦下
        assert r.status_code == 403 and r.json()["code"] in ("NOT_FROM_CLIENT", "REMOTE_KEY_REVOKED")
    assert enroll(gated, username=" ").json() == {"code": "BAD_REQUEST", "message": "账号和口令都要填"}
    assert enroll(gated, password="").status_code == 400


def test_enroll_wrong_password_and_throttle(gated, imported, make_user):
    make_user("zhang")
    for _ in range(5):
        r = enroll(gated, password="wrong")
        assert r.status_code == 401 and r.json()["code"] == "BAD_CREDENTIALS"
    r = enroll(gated)                                        # 口令对了也要等
    assert r.status_code == 429 and r.json()["code"] == "TOO_MANY_ATTEMPTS" and "10 分钟" in r.json()["message"]
    assert enroll(gated, username="ZHANG ").status_code == 429     # 大小写、空格不能绕过
    make_user("li")
    assert enroll(gated, username="li", device="dev-li").status_code == 200   # 别的账号不受影响


def test_enroll_other_login_failures_pass_through(gated, imported, make_user):
    make_user("gone", is_active=False)
    r = enroll(gated, username="gone")
    assert r.status_code == 401 and r.json()["code"] == "ACCOUNT_DISABLED"
    assert throttle.minutes_to_wait("gone") == 0             # 只有口令错才计数


def test_enroll_needs_a_device_id_and_free_keys(gated, admin_client, make_user):
    admin_client.post("/api/ops/remote-keys/import", json=keys_file(n=1))
    make_user("zhang")
    make_user("li")
    r = enroll(gated, device="")
    assert r.status_code == 422 and r.json()["code"] == "REMOTE_BAD_DEVICE"
    assert enroll(gated, device="x" * 65).json()["code"] == "REMOTE_BAD_DEVICE"
    assert enroll(gated).status_code == 200
    r = enroll(gated, username="li", device="dev-li")
    assert r.status_code == 422 and r.json()["code"] == "REMOTE_NO_KEYS"


def test_fourth_device_evicts_the_oldest(gated, admin_client, make_user, db, audit_rows):
    admin_client.post("/api/ops/remote-keys/import", json=keys_file(n=12))
    make_user("zhang")
    confs = [enroll(gated, device=f"dev-{i}").json()["conf"] for i in range(1, 5)]
    assert len(set(confs)) == 4
    rows = db.scalars(select(RemoteKey).where(RemoteKey.user_id.is_not(None)).order_by(RemoteKey.issued_at)).all()
    assert [r.device_id for r in rows] == ["dev-1", "dev-2", "dev-3", "dev-4"]
    assert [r.revoked_at is not None for r in rows] == [True, False, False, False]   # 最早登记的那台被挤掉
    (ev,) = audit_rows("remote.key.evict")
    assert ev.detail["deviceId"] == "dev-1"
    assert audit_rows("remote.key.issue")[-1].detail["evicted"] == ["张三的电脑（Mac）"]
    # 被挤掉的那台：通道地址被拦，带着「钥匙被收回」的头
    r = frm(gated, rows[0].address).get("/api/auth/me")
    assert r.status_code == 403 and r.headers["X-Rtqen-Key"] == "revoked" and r.json()["code"] == "REMOTE_KEY_REVOKED"
    # 被挤掉的那台重新登录：发一把新的，再挤掉下一台最早的
    assert enroll(gated, device="dev-1").json()["conf"] not in confs


def test_too_many_switches_in_a_day(gated, admin_client, make_user, db):
    admin_client.post("/api/ops/remote-keys/import", json=keys_file(n=20))
    make_user("zhang")
    for i in range(1, 9):                                    # 3 台登记满，之后每台新的挤掉一台：挤到第 5 台为止
        assert enroll(gated, device=f"dev-{i}").status_code == 200
    r = enroll(gated, device="dev-9")
    assert r.status_code == 422 and r.json()["code"] == "REMOTE_TOO_MANY_SWITCHES" and "5 次" in r.json()["message"]
    assert enroll(gated, device="dev-8").status_code == 200  # 已经登记的电脑照常
    # 一天以前收回的不算
    db.execute(RemoteKey.__table__.update().where(RemoteKey.revoked_at.is_not(None))
               .values(revoked_at=datetime.now(timezone.utc) - timedelta(days=2)))
    db.commit()
    assert enroll(gated, device="dev-9").status_code == 200


# ── 通道把关 ────────────────────────────────────────────────

def test_doorbell_can_only_reach_enroll(gated, imported):
    c = frm(gated, DOOR)
    for method, path in (("GET", "/api/auth/me"), ("POST", "/api/auth/login"), ("GET", "/healthz"),
                         ("GET", "/api/remote/enroll"), ("POST", "/api/remote/lan-proof")):
        r = c.request(method, path, json={} if method == "POST" else None)
        assert r.status_code == 403 and r.json() == {"code": "DOORBELL_ONLY", "message": "请先在 RTQEN 客户端里登录"}
        assert "X-Rtqen-Key" not in r.headers
    # 「登录换钥匙」放行（末尾带斜杠、大小写不一样也认）
    assert c.post("/api/remote/enroll", json={}).status_code == 400
    assert c.post("/API/Remote/Enroll/", json={}).status_code != 403


def test_unissued_and_revoked_keys_are_blocked_lan_is_not(gated, imported, make_user):
    c = TestClient(gated)
    r = frm(gated, "10.8.0.12").get("/healthz")            # 没发出去的
    assert r.status_code == 403 and r.headers["X-Rtqen-Key"] == "revoked"
    assert frm(gated, "192.168.1.30").get("/healthz").status_code == 200   # 公司内网
    assert c.get("/healthz").status_code == 200                           # 没有这个头
    # 管理员收回一把发出去的：马上被拦（缓存立刻清掉）
    make_user("zhang")
    assert enroll(gated).status_code == 200
    assert frm(gated, "10.8.0.11").get("/healthz").status_code == 200
    key_id = imported.get("/api/ops/remote-keys").json()["items"][0]["id"]
    assert imported.post(f"/api/ops/remote-keys/{key_id}/revoke").status_code == 204
    assert frm(gated, "10.8.0.11").get("/healthz").headers.get("X-Rtqen-Key") == "revoked"


def test_gate_is_installed_when_the_app_is_created(app, imported):
    def gates() -> int:
        return sum(1 for m in app.user_middleware if m.cls is gate.RemoteGateMiddleware)

    assert gates() == 1                                                   # app/main.py 调了 remote/middleware.py
    gate.install(app)
    assert gates() == 1                                                   # 不重复加
    c = TestClient(app)                                                   # 不用 with（启停钩子没跑）也拦得住
    assert frm(app, DOOR).get("/healthz").status_code == 403
    assert c.get("/healthz").status_code == 200


def test_gate_cache_and_stale_fallback(app, imported, monkeypatch):
    g = service.current_gate()
    assert g.doors == {DOOR} and len(g.blocked) == 4 and g.nets == {"10.8.0."}
    assert g.from_tunnel("10.8.0.77") and not g.from_tunnel("10.80.0.1") and not g.from_tunnel("192.168.1.2")
    assert service.current_gate() is g                                    # 20 秒内不再查库
    service.gate_cache._at -= 30                                           # 过期了
    assert service.gate_cache.get() is None and service.gate_cache.stale() is g
    assert service.net_of("10.8.0.5") == "10.8.0." and service.net_of("nonsense") == ""


# ── 对暗号 ──────────────────────────────────────────────────

def expected_lan_key(uid: str) -> bytes:
    return hmac.new(settings.jwt_signing_key.encode(), f"rtqen-lan:{uid}".encode(), hashlib.sha256).digest()


def test_lan_info_and_proof_match_the_old_algorithm(gated, imported, auth_client):
    c = auth_client(role="presales")
    info = c.get("/api/remote/lan").json()
    uid = str(c.user.id)
    assert info == {"urls": [], "uid": uid, "key": expected_lan_key(uid).hex()}
    assert info["key"] == info["key"].lower() and len(bytes.fromhex(info["key"])) == 32
    nonce = "ab" * 32
    r = frm(gated, "192.168.1.30").post("/api/remote/lan-proof", json={"uid": uid, "nonce": nonce})
    assert r.status_code == 200
    assert r.json() == {"proof": hmac.new(expected_lan_key(uid), nonce.encode(), hashlib.sha256).hexdigest()}
    # 一个固定的例子，免得两边一起算错：密钥 "k"*32、账号全零
    want = hmac.new(hmac.new(b"k" * 32, b"rtqen-lan:00000000-0000-0000-0000-000000000000", hashlib.sha256).digest(),
                    b"00" * 16, hashlib.sha256).hexdigest()
    old, settings.jwt_signing_key = settings.jwt_signing_key, "k" * 32
    try:
        assert service.lan_proof(uuid.UUID(int=0), "00" * 16) == want
    finally:
        settings.jwt_signing_key = old
    assert TestClient(gated).get("/api/remote/lan").status_code == 401     # 要登录


def test_lan_proof_refuses_tunnel_unknown_and_bad_questions(gated, admin_client, imported):
    uid, nonce = str(uuid.uuid4()), "0f" * 16
    for ip in (None, "10.8.0.11", "10.8.0.99"):
        # 经中转来的一律不答（10.8.0.11 还没发出去，被通道把关先拦了；10.8.0.99 是通道网段里的别的地址）
        r = frm(gated, ip).post("/api/remote/lan-proof", json={"uid": uid, "nonce": nonce})
        assert r.status_code == 403 and r.json()["code"] in ("NOT_ON_LAN", "REMOTE_KEY_REVOKED")
    lan = frm(gated, "192.168.1.30")
    for body in ({"uid": "not-a-uuid", "nonce": nonce}, {"uid": uid, "nonce": "0f" * 15}, {"uid": uid, "nonce": "zz" * 16},
                 {"uid": uid, "nonce": "0f" * 65}, {"uid": uid}, {}):
        r = lan.post("/api/remote/lan-proof", json=body)
        assert r.status_code == 400 and r.json() == {"code": "BAD_REQUEST", "message": "题目不对"}


def test_lan_proof_not_answered_before_any_key_is_imported(gated):
    r = frm(gated, "192.168.1.30").post("/api/remote/lan-proof", json={"uid": str(uuid.uuid4()), "nonce": "0f" * 16})
    assert r.status_code == 403 and r.json()["code"] == "NOT_ON_LAN"


# ── 后台 ────────────────────────────────────────────────────

def test_admin_endpoints_need_system_config(auth_client, client):
    c = auth_client(role="presales")
    for method, path in (("GET", "/api/ops/remote-keys"), ("GET", "/api/ops/remote-keys/lan"),
                         ("PUT", "/api/ops/remote-keys/lan"), ("PUT", "/api/ops/remote-keys/client"),
                         ("POST", "/api/ops/remote-keys/import"),
                         ("POST", f"/api/ops/remote-keys/{uuid.uuid4()}/revoke")):
        assert c.request(method, path, json={}).status_code == 403
        assert client.request(method, path, json={}).status_code == 401
    assert c.get("/api/remote/client").json() == {"version": "", "note": ""}   # 登录了都能读


def test_import_skips_existing_and_rejects_bad_files(admin_client, db, audit_rows):
    c = admin_client
    assert c.post("/api/ops/remote-keys/import", json=keys_file(n=2)).json() == {"doors": 1, "keys": 2, "skipped": 0}
    assert c.post("/api/ops/remote-keys/import", json=keys_file(n=3)).json() == {"doors": 0, "keys": 1, "skipped": 3}
    assert audit_rows("remote.key.import")[-1].detail == {"doors": 0, "keys": 1, "skipped": 3}
    door = db.scalar(select(RemoteKey).where(RemoteKey.is_door.is_(True)))
    assert door.conf is None                                              # 门铃钥匙不存配置
    # 名字一样、地址不一样（或反过来）都算已经有
    same_name = {"keys": [{"name": "rtqen-pool-001", "address": "10.8.0.99", "conf": CONF.format(n=99)}]}
    assert c.post("/api/ops/remote-keys/import", json=same_name).json()["skipped"] == 1

    def bad(body, code="REMOTE_IMPORT_BAD"):
        r = c.post("/api/ops/remote-keys/import", json=body)
        assert r.status_code == 422 and r.json()["code"] == code, r.text
        return r.json()["message"]

    bad({}, "REMOTE_IMPORT_EMPTY")
    bad({"doors": [], "keys": []}, "REMOTE_IMPORT_EMPTY")
    assert "没有导入任何东西" in bad({"keys": [None]})
    bad({"keys": [{"name": "", "address": "10.8.0.40", "conf": CONF}]})
    bad({"keys": [{"name": "n" * 65, "address": "10.8.0.40", "conf": CONF}]})
    bad({"keys": [{"name": "k", "address": "not-an-ip", "conf": CONF}]})
    assert "缺少配置内容" in bad({"keys": [{"name": "k", "address": "10.8.0.40", "conf": "nothing"}]})
    # 一把写得不对，前面对的也不导
    before = db.scalar(select(RemoteKey.id).where(RemoteKey.name == "good"))
    bad({"keys": [{"name": "good", "address": "10.8.0.41", "conf": CONF}, {"name": "k", "address": "x", "conf": CONF}]})
    assert before is None and db.scalar(select(RemoteKey.id).where(RemoteKey.name == "good")) is None
    assert c.post("/api/ops/remote-keys/import", content=b"not json").status_code == 400
    assert c.post("/api/ops/remote-keys/import", json=[1, 2]).status_code == 400
    assert c.post("/api/ops/remote-keys/import", content=b"[" + b" " * (2 * 1024 * 1024) + b"]").status_code == 413


def test_overview_counts_and_rows(gated, imported, make_user):
    make_user("zhang", display_name="张三")
    enroll(gated, device="dev-1")
    enroll(gated, device="dev-2")
    o = imported.get("/api/ops/remote-keys").json()
    assert (o["doors"], o["total"], o["free"], o["issued"], o["revoked"]) == (1, 4, 2, 2, 0)
    assert set(o["items"][0]) == {"id", "name", "address", "username", "displayName", "deviceName", "issuedAt", "revokedAt"}
    assert [i["name"] for i in o["items"]] == ["rtqen-pool-002", "rtqen-pool-001"]      # 新发的在前
    assert o["items"][0]["username"] == "zhang" and o["items"][0]["displayName"] == "张三"
    imported.post(f"/api/ops/remote-keys/{o['items'][0]['id']}/revoke")
    o = imported.get("/api/ops/remote-keys").json()
    assert (o["free"], o["issued"], o["revoked"]) == (2, 1, 1)
    assert [i["revokedAt"] is not None for i in o["items"]] == [False, True]            # 收回的排后面


def test_revoke_rules(imported, db, audit_rows):
    r = imported.post(f"/api/ops/remote-keys/{uuid.uuid4()}/revoke")
    assert r.status_code == 422 and r.json()["code"] == "REMOTE_KEY_NOT_FOUND"
    door = db.scalar(select(RemoteKey).where(RemoteKey.is_door.is_(True)))
    assert imported.post(f"/api/ops/remote-keys/{door.id}/revoke").json()["code"] == "REMOTE_KEY_IS_DOOR"
    key = db.scalar(select(RemoteKey).where(RemoteKey.name == "rtqen-pool-001"))
    assert imported.post(f"/api/ops/remote-keys/{key.id}/revoke").status_code == 204
    db.expire_all()
    first = db.get(RemoteKey, key.id).revoked_at
    assert first is not None
    assert imported.post(f"/api/ops/remote-keys/{key.id}/revoke").status_code == 204    # 再收一次不改时间
    db.expire_all()
    assert db.get(RemoteKey, key.id).revoked_at == first
    assert audit_rows("remote.key.revoke")[0].target_id == str(key.id)
    # 收回的钥匙不再发给别人
    assert "rtqen-pool-001" not in [k.name for k in db.scalars(select(RemoteKey).where(
        RemoteKey.user_id.is_(None), RemoteKey.revoked_at.is_(None))).all()]


@pytest.mark.parametrize("raw,want", [
    ("", ""), ("  ", ""), ("http://192.168.1.20:8080", "http://192.168.1.20:8080"),
    ("http://192.168.1.20:8080/", "http://192.168.1.20:8080"), ("HTTP://Server.Local:80", "http://server.local"),
    ("http://server", "http://server"),
])
def test_lan_url_accepted(raw, want):
    assert normalize_lan_url(raw) == want


@pytest.mark.parametrize("raw", [
    "https://192.168.1.20", "192.168.1.20:8080", "http://192.168.1.20:8080/api", "http://192.168.1.20/?a=1",
    "http://u:p@192.168.1.20", "http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080",
    "ftp://x", "http://" + "a" * 200, "http://",
])
def test_lan_url_rejected(raw):
    from app.core.errors import ApiError
    with pytest.raises(ApiError) as e:
        normalize_lan_url(raw)
    assert e.value.status == 400 and e.value.code == "BAD_LAN_URL"


def test_set_lan_url_and_client_version(admin_client, auth_client, audit_rows):
    c = admin_client
    assert c.put("/api/ops/remote-keys/lan", json={"url": "http://192.168.1.20:8080/"}).json() == {"url": "http://192.168.1.20:8080"}
    assert c.get("/api/ops/remote-keys/lan").json() == {"url": "http://192.168.1.20:8080"}
    assert audit_rows("remote.lan_url")[-1].detail == {"url": "http://192.168.1.20:8080"}
    user = auth_client(role="presales")
    assert user.get("/api/remote/lan").json()["urls"] == ["http://192.168.1.20:8080"]
    assert c.put("/api/ops/remote-keys/lan", json={"url": "https://x"}).json()["code"] == "BAD_LAN_URL"
    assert c.put("/api/ops/remote-keys/lan", json={"url": ""}).json() == {"url": ""}

    assert c.put("/api/ops/remote-keys/client", json={"version": " 2026.12.28 ", "note": " 找 IT 拿 "}).json() == {
        "version": "2026.12.28", "note": "找 IT 拿"}
    assert user.get("/api/remote/client").json() == {"version": "2026.12.28", "note": "找 IT 拿"}
    for v in ("2026", "1.2.3.4.5", "2026.12.a", "20261.1", "1..2", "v1.2"):
        r = c.put("/api/ops/remote-keys/client", json={"version": v, "note": ""})
        assert r.status_code == 400 and r.json()["code"] == "BAD_CLIENT_VERSION", v
    assert c.put("/api/ops/remote-keys/client", json={"version": "", "note": "字" * 201}).json()["code"] == "BAD_CLIENT_NOTE"
    assert c.put("/api/ops/remote-keys/client", json={"version": "", "note": ""}).json() == {"version": "", "note": ""}


# ── 输错口令的次数限制 ──────────────────────────────────────

class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.t

    def add(self, **kw) -> None:
        self.t += timedelta(**kw)


def test_throttle_five_fails_lock_ten_minutes():
    clock = Clock()
    t = LoginThrottle(now=clock)
    for _ in range(4):
        t.fail("Zhang")
    assert t.minutes_to_wait("zhang") == 0
    t.fail(" zhang ")
    assert t.minutes_to_wait("ZHANG") == 10 and t.minutes_to_wait("li") == 0
    clock.add(minutes=9, seconds=30)
    assert t.minutes_to_wait("zhang") == 1                   # 不到一分钟也说 1 分钟
    clock.add(seconds=31)
    assert t.minutes_to_wait("zhang") == 0


def test_throttle_window_and_clear():
    clock = Clock()
    t = LoginThrottle(now=clock)
    for _ in range(4):
        t.fail("zhang")
    clock.add(minutes=11)                                    # 过了 10 分钟，前面的不算了
    t.fail("zhang")
    assert t.minutes_to_wait("zhang") == 0
    for _ in range(3):
        t.fail("zhang")
    t.clear("zhang")                                         # 登录成功清零
    for _ in range(4):
        t.fail("zhang")
    assert t.minutes_to_wait("zhang") == 0


def test_throttle_whole_entrance_stops_after_sixty_fails_a_minute():
    clock = Clock()
    t = LoginThrottle(now=clock)
    for i in range(59):
        t.fail(f"user-{i}")
    assert t.minutes_to_wait("someone-else") == 0
    t.fail("user-59")
    assert t.minutes_to_wait("someone-else") == 1
    clock.add(seconds=61)
    assert t.minutes_to_wait("someone-else") == 0
    # 慢慢试（一分钟一换）不触发全局的
    for i in range(100):
        clock.add(seconds=2)
        t.fail(f"slow-{i}")
    assert t.minutes_to_wait("someone-else") == 0


def test_forged_real_ip_header_does_not_open_any_door(gated, imported, make_user):
    """直接连到后端的（比如跑代码的容器）自己写一个 X-Real-IP：冒充不了内网电脑，也冒充不了门铃钥匙。"""
    make_user("zhang")
    body = {"uid": str(uuid.uuid4()), "nonce": "0f" * 16}
    for real in ("10.8.0.99", "172.31.92.5"):          # 从通道来的、从跑代码的容器来的
        c = TestClient(gated, client=(real, 50000), headers={"X-Real-IP": "192.168.1.5"})
        r = c.post("/api/remote/lan-proof", json=body)
        assert r.status_code == 403 and r.json()["code"] == "NOT_ON_LAN", real
    c = TestClient(gated, client=("172.31.92.5", 50000), headers={"X-Real-IP": DOOR})
    r = c.post("/api/remote/enroll", json={"username": "zhang", "password": DEFAULT_PASSWORD, "deviceId": "d"})
    assert r.status_code == 403 and r.json()["code"] == "NOT_FROM_CLIENT"


def test_revoked_key_cannot_hide_behind_a_header(gated, imported):
    r = TestClient(gated, client=("10.8.0.12", 50000), headers={"X-Real-IP": "192.168.1.5"}).get("/healthz")
    assert r.status_code == 403 and r.headers["X-Rtqen-Key"] == "revoked"
    # 来访地址没配对、后端看到的是 nginx 自己的：头里写着收回的钥匙，照样拦
    assert TestClient(gated, client=("172.31.90.3", 50000), headers={"X-Real-IP": "10.8.0.12"}).get("/healthz").status_code == 403


def test_enroll_and_login_share_one_count(gated, imported, make_user):
    """在平时的登录那里猜过的次数，「登录换钥匙」这里也算。"""
    make_user("zhang")
    lan = frm(gated, "192.168.1.30")
    for _ in range(5):
        assert lan.post("/api/auth/login", json={"username": "zhang", "password": "wrong"}).status_code == 401
    assert enroll(gated).status_code == 429


# ── WebSocket 也拦 ──────────────────────────────────────────

def test_websockets_go_through_the_same_gate(gated, imported, monkeypatch):
    from starlette.websockets import WebSocket, WebSocketDisconnect

    from app.modules.remote.gate import RemoteGateMiddleware

    async def inner(scope, receive, send):
        ws = WebSocket(scope, receive, send)
        await ws.accept()
        await ws.send_text("进来了")
        await ws.close()

    def code(ip: str, real_ip: str | None = None, path: str = "/ws") -> int:
        c = TestClient(RemoteGateMiddleware(inner), client=(ip, 5000), headers={"X-Real-IP": real_ip} if real_ip else {})
        try:
            with c.websocket_connect(path) as ws:
                assert ws.receive_text() == "进来了"
                return 0
        except WebSocketDisconnect as e:
            return e.code

    assert code("192.168.1.9") == 0                                      # 公司内网不受影响
    assert code("127.0.0.1") == 0
    assert code("10.8.0.11") == 1008                                     # 没发出去的钥匙
    assert code("192.168.1.9", real_ip="10.8.0.11") == 1008
    assert code(DOOR) == 1008 and code(DOOR, path="/api/remote/enroll") == 1008     # 门铃钥匙只能登录换钥匙

    service.gate_cache.clear()

    def down():
        raise RuntimeError("数据库问不到")

    monkeypatch.setattr(service, "current_gate", down)
    monkeypatch.setattr(service.gate_cache, "stale", lambda: None)
    assert code("192.168.1.9") == 1008                                   # 查不到谁要拦：先不放
