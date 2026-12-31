"""部署配置：新搬进地基的几项，和启动前的兜底检查。"""
import pytest

from app.core.config import Settings
from app.goose.settings import GooseSettings

KEY = "k" * 40


@pytest.fixture(autouse=True)
def _no_dev_switch(monkeypatch):
    """测试平时开着本机开发的开关（见 tests/conftest.py）；这里查的是部署时的样子，先关掉。"""
    monkeypatch.delenv("JWT_ALLOW_INSECURE_DEV_KEY", raising=False)
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "Own-first-pass-9")


def make(**kw) -> Settings:
    return Settings(_env_file=None, jwt_signing_key=KEY, **kw)


def test_defaults_of_the_moved_settings(monkeypatch):
    for name in ("FILES_ROOT", "NODE_IS_HEADQUARTERS", "KB_SYNC_SECONDS", "SEARXNG_URL",
                 "DINGTALK_APP_KEY", "DINGTALK_APP_SECRET"):
        monkeypatch.delenv(name, raising=False)
    s = make()
    assert s.files_root == "" and str(s.files_dir) == "data/files"
    assert s.node_is_headquarters is None and s.is_headquarters is False
    assert s.kb_sync_seconds == 15
    assert s.searxng_url == "" and s.dingtalk_app_key == "" and s.dingtalk_app_secret == ""


def test_moved_settings_come_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("FILES_ROOT", str(tmp_path))
    monkeypatch.setenv("NODE_IS_HEADQUARTERS", "true")
    monkeypatch.setenv("KB_SYNC_SECONDS", "0")
    monkeypatch.setenv("SEARXNG_URL", "http://searx.test")
    monkeypatch.setenv("DINGTALK_APP_KEY", "ding-key")
    monkeypatch.setenv("DINGTALK_APP_SECRET", "ding-secret")
    s = make()
    assert s.files_dir == tmp_path and s.is_headquarters is True and s.kb_sync_seconds == 0
    assert (s.searxng_url, s.dingtalk_app_key, s.dingtalk_app_secret) == ("http://searx.test", "ding-key", "ding-secret")


def test_moved_settings_come_from_the_env_file(monkeypatch, tmp_path):
    for name in ("FILES_ROOT", "NODE_IS_HEADQUARTERS", "DINGTALK_APP_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("FILES_ROOT=/srv/files\nNODE_IS_HEADQUARTERS=1\nDINGTALK_APP_KEY=from-file\n", encoding="utf-8")
    s = Settings(_env_file=str(env), jwt_signing_key=KEY)
    assert str(s.files_dir) == "/srv/files" and s.is_headquarters is True and s.dingtalk_app_key == "from-file"


def test_unset_settings_still_follow_a_later_environment_change(monkeypatch, tmp_path):
    """没配时留空，取的时候再看一眼环境变量：测试里临时改 FILES_ROOT / NODE_IS_HEADQUARTERS 要管用。"""
    monkeypatch.setenv("FILES_ROOT", "")
    monkeypatch.setenv("NODE_IS_HEADQUARTERS", "")
    s = make()
    assert s.node_is_headquarters is None and s.is_headquarters is False
    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "later"))
    monkeypatch.setenv("NODE_IS_HEADQUARTERS", "on")
    assert s.files_dir == tmp_path / "later" and s.is_headquarters is True


def test_modules_read_the_moved_settings_from_core(monkeypatch, tmp_path):
    """资料、组织两块原来自己读环境变量；地基有了同名的配置以后，它们用地基的。"""
    from app.core.config import settings
    from app.modules.documents import service as doc_service
    from app.modules.documents import storage
    from app.modules.org import env as org_env

    monkeypatch.setenv("FILES_ROOT", "")
    monkeypatch.setenv("NODE_IS_HEADQUARTERS", "")
    monkeypatch.setenv("DINGTALK_APP_KEY", "")
    monkeypatch.setattr(settings, "files_root", str(tmp_path / "core"))
    monkeypatch.setattr(settings, "node_is_headquarters", True)
    monkeypatch.setattr(settings, "dingtalk_app_key", "core-key")
    monkeypatch.setattr(settings, "dingtalk_app_secret", "core-secret")
    assert storage.files_root() == str(tmp_path / "core")
    assert org_env.files_root() == tmp_path / "core"
    assert doc_service.is_headquarters() is True
    assert (org_env.dingtalk_app_key(), org_env.dingtalk_app_secret()) == ("core-key", "core-secret")

    monkeypatch.setattr(settings, "node_is_headquarters", False)      # 明说了不是，就不再看环境变量
    monkeypatch.setenv("NODE_IS_HEADQUARTERS", "true")
    assert doc_service.is_headquarters() is False and settings.is_headquarters is False


def test_env_file_values_reach_the_code_that_uses_them(tmp_path, monkeypatch):
    """server/.env 里写的 KB_SYNC_SECONDS、SEARXNG_URL、DWSIM_TOKEN：资料、工具两块都从 settings 取，所以写在哪边都认。"""
    from app.core.config import settings
    from app.modules.documents import router as doc_router
    from app.tools import outbound

    for name in ("KB_SYNC_SECONDS", "SEARXNG_URL", "DWSIM_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("KB_SYNC_SECONDS=40\nSEARXNG_URL=http://searx.file\nDWSIM_TOKEN=tok\n", encoding="utf-8")
    s = Settings(_env_file=str(env), jwt_signing_key=KEY)
    assert (s.kb_sync_seconds, s.searxng_url, s.dwsim_token_value) == (40, "http://searx.file", "tok")

    for field in ("kb_sync_seconds", "searxng_url", "dwsim_token"):
        monkeypatch.setattr(settings, field, getattr(s, field))
    assert doc_router._sync_seconds() == 40
    assert outbound.searx_url(None) == "http://searx.file"            # 配了就不去看系统设置
    assert settings.dwsim_token_value == "tok"
    # 没配的：口令在环境变量里临时改也认（测试里常这么用）
    monkeypatch.setattr(settings, "dwsim_token", "")
    assert settings.dwsim_token_value == ""
    monkeypatch.setenv("DWSIM_TOKEN", " s3cret ")
    assert settings.dwsim_token_value == "s3cret"


@pytest.mark.parametrize("password", ["", "   "])
def test_empty_admin_seed_password_is_refused(password):
    with pytest.raises(RuntimeError, match="SEED_ADMIN_PASSWORD"):
        make(seed_admin_password=password).check()


def test_empty_admin_seed_username_is_refused():
    with pytest.raises(RuntimeError, match="SEED_ADMIN_USERNAME"):
        make(seed_admin_username=" ").check()


def test_check_still_refuses_the_dev_key_and_short_keys():
    make().check()
    with pytest.raises(RuntimeError, match="JWT_SIGNING_KEY"):
        Settings(_env_file=None, jwt_signing_key="short").check()
    with pytest.raises(RuntimeError, match="开发默认值"):
        Settings(_env_file=None, jwt_signing_key="dev-only-signing-key-change-in-deployment!").check()


def test_goose_finds_our_tools_on_the_dev_port_by_default():
    """本机开发后端听 8290（界面的开发转发也指着它）；容器里后端听别的端口时要配 STEWARD_MCP_URL。"""
    assert GooseSettings.model_fields["steward_mcp_url"].default == "http://127.0.0.1:8290/mcp"


def test_the_public_default_admin_password_is_refused():
    with pytest.raises(RuntimeError, match="公开的默认口令"):
        make(seed_admin_password="Admin@12345").check()
    make(seed_admin_password="Admin@12345", jwt_allow_insecure_dev_key=True).check()      # 本机开发的开关开着才放行


def test_seeded_admin_must_change_the_first_password(monkeypatch):
    from fastapi.testclient import TestClient

    from app.core import db as core_db
    from app.core.config import settings
    from app.main import create_app
    from tests import dbs

    monkeypatch.setattr(settings, "jwt_allow_insecure_dev_key", False)
    monkeypatch.setattr(settings, "seed_admin_password", "Own-first-pass-9")
    dbs.init_fresh()
    try:
        c = TestClient(create_app())
        body = c.post("/api/auth/login", json={"username": "admin", "password": "Own-first-pass-9", "terminalId": "t"}).json()
        assert body["profile"]["mustChangePassword"] is True
        c.headers.update({"Authorization": f"Bearer {body['token']}", "X-Terminal-Id": "t"})
        assert c.get("/api/users").json()["code"] == "PASSWORD_CHANGE_REQUIRED"
        assert c.post("/api/auth/change-password", json={"oldPassword": "Own-first-pass-9", "newPassword": "Another-pass-10"}).status_code == 200
        assert c.get("/api/users").status_code == 200
    finally:
        core_db.dispose_engine()
        dbs.drop_used()


def test_blocked_nets_are_checked_at_start():
    make(blocked_client_nets="172.31.92.0/24, 172.31.93.0/24").check()
    with pytest.raises(RuntimeError, match="BLOCKED_CLIENT_NETS"):
        make(blocked_client_nets="172.31.92").check()


@pytest.mark.parametrize("runner,tools,dev,ok", [
    ("local", "shell,write", False, False), ("local", "shell", True, True), ("docker", "shell", False, True),
    (" Docker ", "shell", False, True), ("local", "", False, True),
])
def test_shell_tools_need_a_container_per_user(runner, tools, dev, ok):
    s = GooseSettings(_env_file=None, goose_runner=runner, goose_developer_tools=tools)
    if ok:
        s.check(dev=dev)
    else:
        with pytest.raises(RuntimeError, match="GOOSE_DEVELOPER_TOOLS"):
            s.check(dev=dev)


def test_the_app_refuses_to_start_with_unisolated_shell_tools(monkeypatch):
    from app import main
    from app.core.config import settings
    from app.goose.settings import goose_settings

    monkeypatch.setattr(settings, "jwt_allow_insecure_dev_key", False)
    monkeypatch.setattr(settings, "seed_admin_password", "Own-first-pass-9")
    monkeypatch.setattr(goose_settings, "goose_runner", "local")
    monkeypatch.setattr(goose_settings, "goose_developer_tools", ["shell"])
    with pytest.raises(RuntimeError, match="GOOSE_RUNNER=docker"):
        main.create_app()
