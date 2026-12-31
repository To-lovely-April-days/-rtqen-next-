"""全体测试共用的东西。用法见 server/README.md 的「写测试」一节。

每个用例一个全新的 SQLite 内存库（已建表、已放好公司、内置角色、系统管理员）。
加 ``--pg`` 就换成真的 PostgreSQL，每个用例一个全新的库，见 ``tests/dbs.py``。

fixture：
- ``app``            建好的 FastAPI 应用
- ``client``         没登录的 TestClient
- ``db``             一个数据库会话（看库、直接摆数据用；改了要自己 commit）
- ``admin_client``   以系统管理员登录好的 TestClient
- ``make_user``      直接在库里建账号：make_user("zhang", role="presales", permissions=[...]) → AppUser
- ``login_as``       登录并返回带好请求头的 TestClient：login_as("zhang")
- ``auth_client``    上面两步合一：auth_client(role="presales") 或 auth_client(permissions=["price.view"])
- ``kb``             内存里的假知识库（每个用例清空）
- ``set_config``     改一项运行参数：set_config("app.drive_only", "on")
- ``audit_rows``     查操作记录：audit_rows(action="authz.denied") → [AuditLog]

常量：ADMIN_USERNAME / ADMIN_PASSWORD / DEFAULT_PASSWORD。
"""
from __future__ import annotations

import os
import uuid

# 要赶在 app.core.config 被引入之前定好
os.environ.setdefault("JWT_SIGNING_KEY", "test-signing-key-0123456789-abcdefghij-XYZ")
os.environ["JWT_ALLOW_INSECURE_DEV_KEY"] = "true"          # 本机开发的开关：测试用管理员的默认口令，也不要求先改
os.environ["SEED_ADMIN_PASSWORD"] = "Admin@12345"
os.environ.setdefault("PASSWORD_ITERATIONS", "1000")       # 口令哈希调小，测试跑得快
os.environ.setdefault("AUDIT_STRICT", "true")              # 操作记录写不进去直接报错，免得悄悄丢
os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
os.environ.setdefault("SEED_CONFIG", '{"app.drive_only": "off"}')   # 测试里默认不收员工的权限
os.environ["RAGFLOW_URL"] = ""                             # 测试一律用假知识库
# 开发机上自己配的这几项不带进测试：用例里要用时自己 monkeypatch.setenv（资料、组织两块在 settings 里空着时会再看环境变量）
for _name in ("FILES_ROOT", "NODE_IS_HEADQUARTERS", "SEARXNG_URL", "DINGTALK_APP_KEY", "DINGTALK_APP_SECRET"):
    os.environ[_name] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core import db as core_db  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.kb_gateway import fake_kb  # noqa: E402
from tests import dbs  # noqa: E402

ADMIN_USERNAME = settings.seed_admin_username
ADMIN_PASSWORD = settings.seed_admin_password
DEFAULT_PASSWORD = "Passw0rd-test"


# 要在好几个线程里同时用库的测试：真的起着后端（``live``）、开着应用的事件循环和后台任务（``chat_as``），
# 或者自己标了 ``@pytest.mark.file_db`` 的。见下面 ``app``。
_NEED_FILE_DB = {"live", "chat_as"}


@pytest.fixture(autouse=True)
def _no_login_locks():
    """输错口令的次数记在内存里、整个进程共用：每个用例从零数起。"""
    from app.modules.accounts import throttle

    throttle.reset()
    yield
    throttle.reset()


@pytest.fixture()
def app(request):
    """平时一个用例一个内存库（快）。但共用的内存库是整张表上锁，两个连接撞上时**当场**报 table is locked，
    不会等——真的数据库（PostgreSQL，或者一个 SQLite 文件）都是等对方放手。所以后台线程和请求会同时碰库的测试换成
    临时文件里的 SQLite，它撞上了会等（默认最多 5 秒），和正式环境一样；这时候还报锁就是代码真有毛病。"""
    if not dbs.ON_PG and (request.node.get_closest_marker("file_db") or _NEED_FILE_DB & set(request.fixturenames)):
        path = request.getfixturevalue("tmp_path_factory").mktemp("db") / "test.db"
        core_db.init_engine(f"sqlite+pysqlite:///{path}")
    else:
        dbs.init_fresh()
    from app.main import create_app

    application = create_app()
    yield application
    left = dbs.open_transactions()
    core_db.dispose_engine()
    dbs.drop_used()
    assert not left, "用完没有收尾的事务（PostgreSQL 上会一直占着锁和连接）：" + "；".join(left)


@pytest.fixture()
def client(app):
    return TestClient(app, headers={"X-Terminal-Id": "t-anon"})


@pytest.fixture()
def db(app):
    session = core_db.new_session()
    yield session
    session.rollback()
    session.close()


@pytest.fixture()
def kb():
    fake = fake_kb()
    fake.reset()
    yield fake
    fake.reset()


@pytest.fixture()
def make_user(app):
    """直接在库里建账号（不走接口）。

    make_user(username=None, *, role="presales", permissions=None, classifications=None,
              password=DEFAULT_PASSWORD, kind="Employee", display_name=None, **别的 AppUser 列)

    - ``role``：角色代号。内置的有 admin / presales / aftersales / customer / hq_reviewer / purchasing；
      给一个没有的代号就新建这个角色。
    - ``permissions`` / ``classifications``：给了就新建一个专用角色（代号自动起），正好是这些权限和密级。
    """
    from sqlalchemy import select

    from app.core.security import hash_password
    from app.modules.accounts.models import AppUser, Company, Role

    def _make(username: str | None = None, *, role: str | None = "presales",
              permissions: list[str] | None = None, classifications: list[str] | None = None,
              password: str = DEFAULT_PASSWORD, kind: str = "Employee",
              display_name: str | None = None, **columns):
        with core_db.session_scope() as s:
            company = s.scalars(select(Company)).first()
            role_row = None
            if permissions is not None or classifications is not None:
                role_row = Role(id=uuid.uuid4(), code=f"t_{uuid.uuid4().hex[:10]}", name="测试角色",
                                permissions=list(permissions or []),
                                classifications=list(classifications or ["Internal", "Public"]))
                s.add(role_row)
            elif role is not None:
                role_row = s.scalar(select(Role).where(Role.code == role))
                if role_row is None:
                    role_row = Role(id=uuid.uuid4(), code=role, name=role, permissions=[],
                                    classifications=["Internal", "Public"])
                    s.add(role_row)
            s.flush()
            username = username or f"u_{uuid.uuid4().hex[:8]}"
            if kind == "Customer":
                columns.setdefault("customer_no", "C-" + uuid.uuid4().hex[:6])
            user = AppUser(id=uuid.uuid4(), username=username, display_name=display_name or username,
                           password_hash=hash_password(password),
                           role_id=role_row.id if role_row else None,
                           company_id=columns.pop("company_id", None) or company.id, kind=kind, **columns)
            s.add(user)
            s.flush()
            s.refresh(user)
            s.expunge_all()
            return user

    return _make


@pytest.fixture()
def login_as(app):
    """login_as(username, password=DEFAULT_PASSWORD, terminal_id=None) → 带好令牌和终端号的 TestClient。

    返回的 client 上多两个属性：``client.profile``（登录返回的档案）、``client.token``。
    同一个账号再登录一次会把前一个 client 顶下线（一个账号只能一处在线）。
    """

    def _login(username: str, password: str = DEFAULT_PASSWORD, terminal_id: str | None = None) -> TestClient:
        terminal_id = terminal_id or f"t-{uuid.uuid4().hex[:8]}"
        c = TestClient(app, headers={"X-Terminal-Id": terminal_id})
        resp = c.post("/api/auth/login", json={"username": username, "password": password, "terminalId": terminal_id})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        c.headers["Authorization"] = f"Bearer {body['token']}"
        c.token = body["token"]          # type: ignore[attr-defined]
        c.profile = body["profile"]      # type: ignore[attr-defined]
        c.terminal_id = terminal_id      # type: ignore[attr-defined]
        return c

    return _login


@pytest.fixture()
def auth_client(make_user, login_as):
    """auth_client(role="presales", permissions=None, classifications=None, username=None, **make_user 的参数)
    → 建一个账号并登录好的 TestClient；``client.user`` 是这个账号（AppUser）。"""

    def _client(role: str | None = "presales", permissions: list[str] | None = None,
                classifications: list[str] | None = None, username: str | None = None, **kwargs) -> TestClient:
        password = kwargs.pop("password", DEFAULT_PASSWORD)
        user = make_user(username, role=role, permissions=permissions, classifications=classifications,
                         password=password, **kwargs)
        c = login_as(user.username, password)
        c.user = user                    # type: ignore[attr-defined]
        return c

    return _client


@pytest.fixture()
def admin_client(login_as):
    """以系统管理员（内置的 admin 账号）登录好的 TestClient。"""
    return login_as(ADMIN_USERNAME, ADMIN_PASSWORD)


@pytest.fixture()
def set_config(app):
    """set_config(key, value)：改一项运行参数（sys_config），马上生效。"""
    from app.core import runtime_config

    def _set(key: str, value: str) -> None:
        with core_db.session_scope() as s:
            runtime_config.set_value(s, key, value)

    return _set


@pytest.fixture()
def audit_rows(app):
    """audit_rows(action=None, username=None) → 按时间先后排的操作记录。"""
    from sqlalchemy import select

    from app.modules.accounts.models import AuditLog

    def _rows(action: str | None = None, username: str | None = None):
        with core_db.session_scope() as s:
            q = select(AuditLog).order_by(AuditLog.id)
            if action:
                q = q.where(AuditLog.action == action)
            if username:
                q = q.where(AuditLog.username == username)
            rows = list(s.scalars(q).all())
            s.expunge_all()
            return rows

    return _rows


def pytest_addoption(parser):
    parser.addoption("--pg", action="store_true", default=False,
                     help="在真的 PostgreSQL 上跑：没给 TEST_DATABASE_URL 就用 pgserver 带的程序在本机临时起一个")


def pytest_configure(config):
    dbs.configure(config)


def pytest_unconfigure(config):
    dbs.unconfigure(config)


def pytest_collection_modifyitems(config, items):
    """标了 goose 的测试：本机没装 goose 就跳过。sqlite_only / pg_only 按这次用的库跳过。"""
    from pathlib import Path

    wrong = "sqlite_only" if dbs.ON_PG else "pg_only"
    for item in items:
        if wrong in item.keywords:
            item.add_marker(pytest.mark.skip(reason="只在 SQLite 上测" if dbs.ON_PG else "要真的 PostgreSQL（加 --pg）"))

    goose = Path(__file__).resolve().parents[2] / "spike" / "goose" / "node_modules" / ".bin" / "goose"
    if goose.exists() or os.environ.get("GOOSE_BIN"):
        return
    skip = pytest.mark.skip(reason="本机没有 goose（spike/goose/node_modules/.bin/goose），跳过")
    for item in items:
        if "goose" in item.keywords:
            item.add_marker(skip)
