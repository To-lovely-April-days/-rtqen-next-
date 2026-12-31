"""个人中心、操作记录查询、系统设置。"""
from datetime import timedelta

from sqlalchemy import select

from app.core.audit import write_audit
from app.core.db import utcnow
from app.modules.accounts.models import AuditLog, SysConfig
from app.modules.org import config_keys


# ── 个人中心 ──

def test_profile_shows_who_i_am(auth_client, client, db):
    assert client.get("/api/profile").status_code == 401
    c = auth_client(role="aftersales", username="zhang", display_name="张伟", employee_no="E-7", department="售后部")
    p = c.get("/api/profile").json()
    assert set(p) == {"username", "displayName", "employeeNo", "department", "role", "company", "classifications",
                      "password", "currentTerminal", "lastLoginAt", "terminals"}
    assert (p["username"], p["displayName"], p["employeeNo"], p["department"]) == ("zhang", "张伟", "E-7", "售后部")
    assert p["role"] == {"code": "aftersales", "name": "售后工程师"}
    assert p["company"] == "上海霍桐实验仪器有限公司"
    assert p["classifications"] == ["Internal", "Public"]
    assert p["password"] == {"selfServiceChange": False, "passwordResetAt": None, "passwordResetBy": None}
    assert p["currentTerminal"] == c.terminal_id and p["lastLoginAt"] and p["terminals"] == []


def test_profile_lists_bound_terminals_and_the_last_reset(admin_client, make_user, login_as):
    zhang = make_user("zhang")
    admin_client.post(f"/api/users/{zhang.id}/terminals", json={"terminalId": "pc-1", "name": "办公室电脑"})
    admin_client.post(f"/api/users/{zhang.id}/reset-password", json={"newPassword": "Reset-12345"})
    c = login_as("zhang", "Reset-12345", terminal_id="pc-1")
    c.post("/api/auth/change-password", json={"oldPassword": "Reset-12345", "newPassword": "Mine-67890"})
    p = c.get("/api/profile").json()
    assert [(t["terminalId"], t["name"]) for t in p["terminals"]] == [("pc-1", "办公室电脑")]
    assert set(p["terminals"][0]) == {"id", "terminalId", "name", "lastSeenAt", "lastIp"}
    assert p["password"]["passwordResetAt"] and p["password"]["passwordResetBy"] == admin_client.profile["id"]


def test_my_audit_only_shows_mine_and_clamps(auth_client, make_user):
    me = auth_client(role="presales", username="zhang")
    other = make_user("other")
    write_audit("doc.upload", user_id=me.user.id, username="zhang", target_type="document", target_id="d1",
                detail={"name": "方案.docx"})
    write_audit("doc.upload", user_id=other.id, username="other")
    rows = me.get("/api/profile/my-audit").json()
    assert [r["action"] for r in rows] == ["doc.upload", "auth.login"]        # 新的在前，只有自己的
    assert set(rows[0]) == {"id", "at", "action", "targetType", "targetId", "result", "detail"}
    assert rows[0]["detail"] == '{"name": "方案.docx"}' and rows[0]["result"] == "Success"   # 细节是一段文字
    assert len(me.get("/api/profile/my-audit?limit=1").json()) == 1
    assert len(me.get("/api/profile/my-audit?limit=0&days=0").json()) == 1    # 乱填的按最小的来


def test_my_audit_export_is_a_csv_and_is_itself_recorded(auth_client, audit_rows):
    me = auth_client(role="presales", username="zhang")
    write_audit("doc.upload", user_id=me.user.id, username="zhang", detail={"name": "=cmd()"})
    r = me.get("/api/profile/my-audit/export")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert 'filename="my-operations.csv"' in r.headers["content-disposition"]
    assert r.content.startswith(b"\xef\xbb\xbf")
    text = r.content.decode("utf-8-sig")
    assert text.splitlines()[0] == "id,at,username,action,target_type,target_id,result,ip,terminal_id,detail"
    assert "doc.upload" in text and "auth.login" in text
    exported = audit_rows("user.export_audit")
    assert len(exported) == 1 and exported[0].username == "zhang" and exported[0].detail["rows"] == 2
    future = (utcnow() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert len(me.get(f"/api/profile/my-audit/export?from={future}").content.decode("utf-8-sig").splitlines()) == 1


# ── 操作记录查询 ──

def test_audit_query_needs_permission_and_filters(admin_client, auth_client, make_user):
    assert auth_client(role="presales").get("/api/audit/logs").status_code == 403
    zhang = make_user("zhang")
    write_audit("doc.upload", user_id=zhang.id, username="zhang", target_type="document", target_id="d1",
                detail={"name": "方案"}, ip="10.0.0.8", terminal_id="pc-1")
    write_audit("doc.delete", "Denied", user_id=zhang.id, username="zhang", target_type="document", target_id="d2")
    write_audit("docx.other", username="li")

    rows = admin_client.get("/api/audit/logs").json()
    assert set(rows[0]) == {"id", "at", "username", "action", "targetType", "targetId", "result", "ip", "terminalId",
                            "detail"}
    assert rows[0]["action"] == "docx.other"                       # 新的在前

    def actions(query):
        return [r["action"] for r in admin_client.get("/api/audit/logs?" + query).json()]

    assert actions("username=zhang") == ["doc.delete", "doc.upload"]
    assert actions("action=doc.") == ["doc.delete", "doc.upload"]          # 操作类型按开头匹配
    assert actions("action=doc") == ["docx.other", "doc.delete", "doc.upload"]
    assert actions("action=doc%25") == []                                  # % 不当通配符
    assert actions("targetType=document&targetId=d1") == ["doc.upload"]
    assert actions("username=zhang&limit=1") == ["doc.delete"]
    assert actions("username=%20&action=doc.upload") == ["doc.upload"]     # 空白的条件当没填
    row = admin_client.get("/api/audit/logs?targetId=d1").json()[0]
    assert (row["ip"], row["terminalId"], row["detail"], row["result"]) == ("10.0.0.8", "pc-1", '{"name": "方案"}', "Success")
    assert admin_client.get("/api/audit/logs?targetId=d2").json()[0]["result"] == "Denied"


def test_audit_query_by_time_and_export(admin_client, db):
    now = utcnow()
    db.add_all([AuditLog(at=now - timedelta(days=3), username="old", action="x.old"),
                AuditLog(at=now - timedelta(days=1), username="mid", action="x.mid")])
    db.commit()

    def stamp(d):
        return (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def users(query):
        return [r["username"] for r in admin_client.get("/api/audit/logs?action=x.&" + query).json()]

    assert users(f"from={stamp(2)}") == ["mid"]
    assert users(f"to={stamp(2)}") == ["old"]
    assert users(f"from={stamp(4)}&to={stamp(0.5)}") == ["mid", "old"]

    r = admin_client.get("/api/audit/logs/export?action=x.")
    assert r.status_code == 200 and 'filename="audit-logs.csv"' in r.headers["content-disposition"]
    lines = r.content.decode("utf-8-sig").splitlines()
    assert len(lines) == 3 and '"x.mid"' in lines[1] and '"x.old"' in lines[2]


# ── 系统设置 ──

def test_config_shows_old_defaults_and_masks_secrets(admin_client, auth_client, set_config):
    assert auth_client(role="presales").get("/api/config").status_code == 403
    set_config("model.chat.api_key", "sk-abcdef123456")
    set_config("home.weather_api_key", "abc")
    cfg = admin_client.get("/api/config").json()
    assert cfg["retrieval.recall_top_k"] == "50" and cfg["upload.max_file_mb"] == "200"     # 老系统的默认值
    assert cfg["intent.project_no_pattern"] == r"P-\d{4}-\d+"
    assert cfg["app.drive_only"] == "off"                       # 库里的值盖过默认值
    assert cfg["auth.self_signup"] == "off"
    assert cfg["auth.jwt_lifetime_minutes"] == "480"
    assert cfg["model.chat.api_key"] == "••••3456"              # 密钥只给后四位
    assert cfg["home.weather_api_key"] == "••••"
    assert "assistant.engine" not in cfg                        # 老的问答方式开关不带过来


def test_every_secret_key_is_masked_and_the_mask_cannot_be_saved_back(admin_client, set_config, db):
    secrets = sorted(k for k in config_keys.known_keys() if "api_key" in k) + ["sync.token", "sync.accept_token"]
    assert len(secrets) == 9
    for k in secrets:
        set_config(k, f"plain-{k}-7890")
    set_config("model.chat.max_tokens", "4096")
    cfg = admin_client.get("/api/config").json()
    assert {k: cfg[k] for k in secrets} == {k: "••••7890" for k in secrets}
    assert "plain-" not in str(cfg)
    assert cfg["model.chat.max_tokens"] == "4096" and cfg["retrieval.context_tokens"] == "6000"    # 数量不是密钥
    r = admin_client.put("/api/config", json={"values": {"sync.token": cfg["sync.token"]}})
    assert r.status_code == 422 and r.json()["code"] == "CONFIG_MASKED_VALUE"
    db.expire_all()
    assert db.get(SysConfig, "sync.token").value == "plain-sync.token-7890"


def test_config_tables_match_the_old_system():
    assert len(config_keys.OLD_KEYS) == 174 and len(set(config_keys.OLD_KEYS)) == 174    # 老系统 176 个常量，去掉一个不要的和一个前缀
    assert len(config_keys.OLD_DEFAULTS) == 116
    assert set(config_keys.OLD_DEFAULTS) <= set(config_keys.OLD_KEYS)
    assert config_keys.NUMERIC_KEYS <= set(config_keys.OLD_KEYS) and len(config_keys.NUMERIC_KEYS) == 47
    assert set(config_keys.CHOICES) <= set(config_keys.OLD_KEYS)
    assert "assistant.engine" not in config_keys.known_keys()
    for k in config_keys.NUMERIC_KEYS & set(config_keys.OLD_DEFAULTS):
        float(config_keys.OLD_DEFAULTS[k])


def test_config_set_takes_effect_at_once_and_is_recorded(admin_client, client, db, audit_rows):
    r = admin_client.put("/api/config", json={"values": {"auth.self_signup": "on", "upload.max_file_mb": "300"}})
    assert r.status_code == 204
    assert client.get("/api/auth/options").json()["signup"] is True
    assert admin_client.get("/api/config").json()["upload.max_file_mb"] == "300"
    row = db.get(SysConfig, "upload.max_file_mb")
    assert row.value == "300" and str(row.updated_by) == admin_client.profile["id"]
    assert audit_rows("config.update")[0].detail == {"keys": ["auth.self_signup", "upload.max_file_mb"]}


def test_config_set_refuses_bad_input_and_saves_nothing(admin_client, db):
    def put(values):
        r = admin_client.put("/api/config", json={"values": values})
        return r.status_code, r.json()["code"], r.json()["message"]

    assert put({"upload.max_file_mb": "300", "uplaod.max_file_mb": "1"}) == (422, "CONFIG_UNKNOWN_KEY", "未知配置键：uplaod.max_file_mb")
    assert put({"assistant.engine": "classic"})[1] == "CONFIG_UNKNOWN_KEY"
    assert put({"upload.max_file_mb": "很大", "model.chat.temperature": "0.3"}) == (422, "CONFIG_NOT_NUMERIC", "这些键要求数值：upload.max_file_mb")
    assert put({"model.chat.temperature": "nan"})[1] == "CONFIG_NOT_NUMERIC"
    code = put({"app.drive_only": "yes"})
    assert code[1] == "CONFIG_BAD_CHOICE" and "app.drive_only（可选 on / off）" in code[2]
    assert put({"assistant.level.deep.effort": "ultra"})[1] == "CONFIG_BAD_CHOICE"
    assert put({"model.chat.api_key": "••••3456"})[1] == "CONFIG_MASKED_VALUE"
    assert db.scalars(select(SysConfig).where(SysConfig.key == "upload.max_file_mb")).first() is None
    assert admin_client.put("/api/config", json={"values": {"app.drive_only": " on "}}).status_code == 204   # 前后空格不算错


def test_other_modules_can_register_their_own_keys(admin_client):
    from app.core import runtime_config

    assert admin_client.put("/api/config", json={"values": {"goose.idle_minutes": "20"}}).status_code == 422
    config_keys.register_keys(numeric=["goose.idle_minutes"], choices={"goose.mode": ("local", "container")})
    runtime_config.register_defaults({"goose.model": "x"})
    try:
        assert admin_client.put("/api/config", json={"values": {"goose.idle_minutes": "20", "goose.mode": "local",
                                                                "goose.model": "y"}}).status_code == 204
        assert admin_client.put("/api/config", json={"values": {"goose.idle_minutes": "abc"}}).json()["code"] == "CONFIG_NOT_NUMERIC"
        assert admin_client.put("/api/config", json={"values": {"goose.mode": "cloud"}}).json()["code"] == "CONFIG_BAD_CHOICE"
    finally:
        config_keys._extra_keys.clear(); config_keys._extra_numeric.clear(); config_keys._extra_choices.clear()
        runtime_config.DEFAULTS.pop("goose.model", None)
