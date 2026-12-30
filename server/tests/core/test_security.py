"""口令哈希和登录令牌。"""
import base64
import time
import uuid

import jwt
import pytest

from app.core import security
from app.core.config import settings

# 同样的参数（PBKDF2-HMAC-SHA256、21 万次、盐 16 字节、哈希 32 字节、口令按 UTF-8）用 Node 的 crypto 另算出来的，
# 格式就是老系统 Pbkdf2PasswordHasher.cs 存进库里的样子。
OLD_STYLE = [
    ("Admin@12345", "pbkdf2$210000$AAECAwQFBgcICQoLDA0ODw==$15XbAuPSPt2Xr8o2ourvF+keSqf0PM5zbyLnRVtU5qs="),
    ("口令Zh0ngwen!", "pbkdf2$210000$8OHSw7Sllod4aVpLPC0eDw==$i+eDNluiwp7OmdcZ8WWpj4SMCwKV5IQIxQulRMwOJ6Q="),
]


@pytest.mark.parametrize("password,stored", OLD_STYLE)
def test_verifies_hash_made_with_old_parameters(password, stored):
    assert security.verify_password(password, stored)
    assert not security.verify_password(password + "x", stored)
    assert not security.verify_password("", stored)


def test_known_pbkdf2_vector():
    # 公开的标准测试值：password / salt / 1 次 / 32 字节
    digest = bytes.fromhex("120fb6cffcf8b32c43e7225256c4f837a86548c92ccc35480805987cb70be17b")
    stored = f"pbkdf2$1${base64.b64encode(b'salt').decode()}${base64.b64encode(digest).decode()}"
    assert security.verify_password("password", stored)


def test_hash_format_and_round_trip(monkeypatch):
    monkeypatch.setattr(settings, "password_iterations", 210_000)
    stored = security.hash_password("Abc12345")
    kind, iterations, salt, digest = stored.split("$")
    assert kind == "pbkdf2" and iterations == "210000"
    assert len(base64.b64decode(salt)) == 16 and len(base64.b64decode(digest)) == 32
    assert security.verify_password("Abc12345", stored)
    assert not security.verify_password("abc12345", stored)
    assert security.hash_password("Abc12345") != stored  # 每次的盐不一样


@pytest.mark.parametrize("stored", ["", None, "plain", "pbkdf2$abc$AA==$AA==", "bcrypt$1$AA==$AA==",
                                    "pbkdf2$1000$***$AA==", "pbkdf2$1000$AA==", "pbkdf2$0$AA==$AA=="])
def test_bad_stored_hash_is_just_wrong(stored):
    assert security.verify_password("whatever", stored) is False


def test_jwt_claims_and_round_trip():
    uid, cid, sid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token = security.issue_jwt(uid, "zhang", "presales", cid, sid, 480)
    assert jwt.get_unverified_header(token)["alg"] == "HS256"
    claims = security.decode_jwt(token)
    assert claims["sub"] == str(uid) and claims["name"] == "zhang" and claims["role"] == "presales"
    assert claims["company"] == str(cid) and claims["sid"] == str(sid)
    assert claims["iss"] == "ht-agent" and claims["aud"] == "ht-agent"
    assert 479 * 60 <= claims["exp"] - time.time() <= 480 * 60 + 1


def test_jwt_expiry_has_30s_leeway():
    def make(exp_delta):
        return jwt.encode({"sub": str(uuid.uuid4()), "sid": str(uuid.uuid4()), "iss": "ht-agent", "aud": "ht-agent",
                           "exp": int(time.time()) + exp_delta}, settings.jwt_signing_key, algorithm="HS256")

    security.decode_jwt(make(-10))            # 过期 10 秒：还在宽限里
    with pytest.raises(security.TokenError):
        security.decode_jwt(make(-120))       # 过期两分钟：不认


def test_jwt_rejects_wrong_key_and_garbage():
    bad = jwt.encode({"sub": "x", "sid": "y", "iss": "ht-agent", "aud": "ht-agent", "exp": int(time.time()) + 60},
                     "another-key-another-key-another-key-0000", algorithm="HS256")
    for token in (bad, "not-a-token", ""):
        with pytest.raises(security.TokenError):
            security.decode_jwt(token)


def test_startup_refuses_dev_key_and_short_key():
    from app.core.config import DEV_SIGNING_KEY, Settings

    with pytest.raises(RuntimeError):
        Settings(jwt_signing_key=DEV_SIGNING_KEY, jwt_allow_insecure_dev_key=False).check()
    Settings(jwt_signing_key=DEV_SIGNING_KEY, jwt_allow_insecure_dev_key=True).check()
    with pytest.raises(RuntimeError):
        Settings(jwt_signing_key="short").check()


def test_plain_postgres_url_uses_psycopg3():
    from app.core.config import Settings

    assert Settings(database_url="postgresql://u:p@h/db").database_url == "postgresql+psycopg://u:p@h/db"
