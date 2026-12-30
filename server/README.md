# 管家后端（Python 版）

约定见 `../docs/架构.md`。这里只讲怎么跑、地基给了什么、怎么写测试。

## 跑起来

```bash
cd server
~/.local/bin/uv sync                      # 装依赖（Python 3.12）
~/.local/bin/uv run pytest -q             # 跑全部测试

# 本机启动（不配数据库就用 ./data/rtqen.db 这个 SQLite 文件）
JWT_SIGNING_KEY=<至少 32 个字符> \
  ~/.local/bin/uv run uvicorn app.main:create_app --factory --port 8080
```

第一次启动会建表，并放进：公司、六个内置角色、系统管理员（默认 `admin` / `Admin@12345`）。

## 环境变量（都在 `app/core/config.py`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATABASE_URL` | `sqlite+pysqlite:///./data/rtqen.db` | 正式用 `postgresql+psycopg://用户:口令@主机:5432/库`（写 `postgresql://` 也认） |
| `DB_AUTO_CREATE` | `true` | 启动时建表 |
| `JWT_SIGNING_KEY` | 开发默认值 | 必须换，至少 32 字节；确实是本机开发才设 `JWT_ALLOW_INSECURE_DEV_KEY=true` |
| `JWT_LIFETIME_MINUTES` | `480` | 库里 `auth.jwt_lifetime_minutes` 有值就按库里的 |
| `SEED_ADMIN_USERNAME` / `SEED_ADMIN_PASSWORD` | `admin` / `Admin@12345` | 只在第一次初始化时用 |
| `SEED_COMPANY_CODE` / `SEED_COMPANY_NAME` / `SEED_COMPANY_SHORT_NAME` | `HT` / 上海霍桐实验仪器有限公司 / 上海霍桐 | 同上 |
| `SEED_CONFIG` | `{}` | 第一次初始化时写进 `sys_config` 的配置，JSON，如 `{"app.drive_only":"off"}` |
| `TOOL_TOKEN_KEY` / `TOOL_TOKEN_MINUTES` | 从 JWT 密钥派生 / `720` | 给 goose 调工具用的身份令牌 |
| `RAGFLOW_URL` / `RAGFLOW_API_KEY` | 空 | 空着用内存里的假知识库 |
| `PASSWORD_ITERATIONS` | `210000` | 新算口令哈希的迭代数（测试里调成 1000） |
| `AUDIT_STRICT` | `false` | 操作记录写不进去时是否直接报错（测试里开着） |

注意：老系统「只开资料夹」（`app.drive_only`）默认是开的，这里照旧。开着时普通员工只剩上传资料和后台管理的权限，不能聊天。要开放就在 `SEED_CONFIG` 或系统设置里关掉。

## 新加一块怎么挂上来（不用改 `app/main.py`）

在 `app/modules/<块>/` 下放这些文件，启动时自动收：

| 文件 | 要有什么 |
|---|---|
| `models.py` | 表（继承 `app.core.db.Base`），建表前自动引入 |
| `router.py` | `router`（一个 `APIRouter`）和/或 `routers`（一组）。地址自己写全（`prefix="/api/xxx"`） |
| `seed.py`（可选） | `seed(db)`：启动时跑，要能反复跑。可选 `ORDER`（小的先跑，默认 100；账号是 0） |

另外：`app/tools/server.py` 里有 `mount(app)` 就调；`app/goose/router.py` 里有 `router` / `routers` 就挂。
这些文件里如果有 `on_startup(app)`、`on_shutdown(app)`（普通函数或 async）或 `lifespan(app)`（async 上下文管理器），启停时会调。

## 地基给了什么（`app/core`）

```python
from app.core.config import settings
from app.core.db import Base, get_db, session_scope, JSONType, UtcDateTime, utcnow, new_id, strip_nul
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.core.deps import CurrentUser, current_user, require_permission, require_any_permission, deny
from app.core.audit import write_audit
from app.core.identity import issue_tool_token, verify_tool_token, user_from_tool_token
from app.core.kb_gateway import KbGateway, Chunk, KbDocStatus, get_kb_gateway
from app.core import runtime_config          # get_str / get_int / set_value / register_defaults
from app.core.security import hash_password, verify_password, issue_jwt, decode_jwt
from app.modules.accounts.models import AppUser, Role, Company, Department, Position, UserTerminal, SysConfig, AuditLog
from app.modules.accounts.permissions import PermissionKeys, RoleCodes, Classification, UserKind, AuditResult
```

几条要记住的：

- **数据库会话不自动提交。** 接口里 `db: Session = Depends(get_db)`，改完自己 `db.commit()`。请求之外用 `with session_scope() as db:`（正常结束自动提交）。
- **表**：主键用 `Uuid` + `default=new_id`；时间列用 `UtcDateTime`（读出来一律带 UTC 时区）；JSON 列用 `JSONType`；枚举存首字母大写的字符串。表名列名照老库。
- **出错**：`raise ApiError.rule("CODE", "给人看的话")`（422）、`ApiError.forbidden(...)`（403）、`ApiError.not_found(...)`（404）、`ApiError.not_ready(...)`（501，还没做的）。要多带字段：`ApiError(401, "CODE", "话", signup={...})`。返回一律是 `{"code","message"}`。
- **字段名**：请求体的模型继承 `CamelModel`（Python 里写 `display_name`，对外是 `displayName`）。返回值直接给 camelCase 的字典就行。
- **当前是谁**：`me: CurrentUser = Depends(current_user)`；要权限用 `Depends(require_permission("user.manage"))`（没有 → 403 `FORBIDDEN` 并记一条 `authz.denied`）。`CurrentUser` 有：`id`、`username`、`display_name`、`role_code`、`role_id`、`company_id`、`permissions`、`classifications`、`kind`、`customer_no`、`department_id`、`department`、`ip`、`terminal_id`、`drive_only`，以及 `has(key)`、`can_see(密级)`。匿名接口不要挂这两个依赖。
- **操作记录**：`write_audit("doc.upload", user=me, target_type="document", target_id=doc.id, detail={...})`。它单独开连接写，业务回滚也不丢。**调它之前先 `db.commit()`**（或者这个请求还没写过库）：PostgreSQL 上无所谓，SQLite（测试）同一时刻只让一个连接写，业务里有没提交的写时它写不进去，测试会直接报错。
- **空字符**：写库前自动去掉字符串和 JSON 里的 0x00，不用自己管。
- **运行参数**（`sys_config`）：`runtime_config.get_str(db, "键", "默认")`；自己这块的默认值用 `runtime_config.register_defaults({...})` 登记。
- **工具里认人**：`me = user_from_tool_token(db, 请求头里的 Authorization)`，不过会抛 401 的 `ApiError`。权限按当下库里的算；`me.extra["goose_session_id"]` 是 goose 会话编号。
- **知识库**：`kb: KbGateway = Depends(get_kb_gateway)`。`status()` 返回 `KbDocStatus(state, progress, message, chunk_count, enabled)`，`state` 是 `pending` / `running` / `done` / `failed`。真实现写在 `app/ragflow/client.py`，类名 `RagflowGateway`，用 `RagflowGateway(base_url=..., api_key=...)` 建。
- **角色的密级**：`role.classifications` 在代码里是 `["Confidential","Internal","Public"]`；库里照老库存成 `[0,1,2]`。
- **登录时查「自己注册的」**：做注册那块的人调 `app.modules.accounts.service.register_signup_lookup(fn)`，`fn(db, username, password)` 口令对得上才返回 `{"status": "Pending"|"Rejected", "approverName": ..., "note": ...}`。

## 写测试

`tests/conftest.py` 里的 fixture，直接在测试函数的参数里写名字就能用。每个用例一个全新的 SQLite 内存库（已建表、已有公司、内置角色、系统管理员；`app.drive_only` 关着）。

| fixture | 用法 |
|---|---|
| `app` | 建好的 FastAPI 应用 |
| `client` | 没登录的 `TestClient` |
| `admin_client` | 以系统管理员登录好的 `TestClient` |
| `auth_client` | `auth_client(role="presales")` 或 `auth_client(permissions=["price.view"], classifications=["Internal"])` → 建一个账号并登录好的 `TestClient`。`c.user` 是账号，`c.profile` 是登录返回的档案，`c.token`、`c.terminal_id` |
| `make_user` | `make_user("zhang", role="aftersales", department="售后部", is_active=True, ...)` → 直接在库里建账号，返回 `AppUser`。口令默认是 `DEFAULT_PASSWORD` |
| `login_as` | `login_as("zhang")` / `login_as("zhang", "口令", terminal_id="pc-1")` → 登录好的 `TestClient`。同一个账号再登录会把前一个顶下线 |
| `db` | 一个数据库会话，看库或摆数据用（改了要 `db.commit()`；别的连接改过之后要 `db.expire_all()` 再看） |
| `kb` | 内存里的假知识库（每个用例清空）。`kb.ensure_dataset(key, name)`、`kb.add_text(dataset_id, "文件名", "内容")` 一步放进解析好的文件 |
| `set_config` | `set_config("app.drive_only", "on")` 改一项运行参数 |
| `audit_rows` | `audit_rows("authz.denied")` / `audit_rows(username="zhang")` → 操作记录列表 |

常量：`from tests.conftest import ADMIN_USERNAME, ADMIN_PASSWORD, DEFAULT_PASSWORD`。

```python
def test_only_purchasing_sees_prices(auth_client):
    assert auth_client(role="purchasing").get("/api/prices").status_code == 200
    assert auth_client(role="aftersales").get("/api/prices").status_code == 403
```

要连本机 goose 的测试标 `@pytest.mark.goose`，没装 goose 时自动跳过。

## 账号这块（`app/modules/accounts`）已有的接口

- `POST /api/auth/login`、`POST /api/auth/logout`、`GET /api/auth/me`、`POST /api/auth/change-password`
- `GET/POST /api/roles`、`PUT /api/roles/{id}`
- `GET/POST /api/users`、`POST /api/users/{id}/role`、`/deactivate`、`/reactivate`、`/reset-password`、`POST /api/users/deactivate-batch`、`GET /api/users/{id}/audit-export`、`POST /api/users/{id}/terminals`、`DELETE /api/users/terminals/{绑定编号}`

没在这里的（归组织那块）：`/api/auth/options`、`/api/auth/positions`、`/api/auth/signup`、部门、职位、注册审批、头像 `/api/avatars/{编号}`、个人中心、操作记录查询。
