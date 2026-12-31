# 管家后端（Python 版）

约定见 `../docs/架构.md`。这里只讲怎么跑、地基给了什么、怎么写测试。

## 跑起来

```bash
cd server
~/.local/bin/uv sync                      # 装依赖（Python 3.12）
~/.local/bin/uv run pytest -q             # 跑全部测试（部署文件的检查 ../deploy/tests 也在里面）
~/.local/bin/uv run pytest -q -n 3 --dist loadfile   # 分三份同时跑，约 45 秒
~/.local/bin/uv run pytest -q -n 3 --dist loadfile --pg   # 在真的 PostgreSQL 16 上跑（本机临时起一个，跑完删掉），约 80 秒
~/.local/bin/uv run ruff check app tests  # 只查真的错（没定义的名字、没用到的引入），不管排版；不要拿它整理全仓库的格式

# 本机启动（不配数据库就用 ./data/rtqen.db 这个 SQLite 文件）
JWT_ALLOW_INSECURE_DEV_KEY=true \
  ~/.local/bin/uv run uvicorn app.main:create_app --factory --port 8290
```

**本机开发一律用 8290 端口**：界面的开发转发（`web/vite.config.ts`）和 goose 找我们工具的默认地址（`STEWARD_MCP_URL`）都指着它。
容器里后端听的是 8080，镜像里已经设好 `STEWARD_MCP_URL=http://127.0.0.1:8080/mcp`。

第一次启动会建表，并放进：公司、六个内置角色、系统管理员（`admin`，口令是 `SEED_ADMIN_PASSWORD`；第一次登录要先改掉。本机开发设 `JWT_ALLOW_INSECURE_DEV_KEY=true` 可以用默认的 `Admin@12345`、也不用先改）。

## 环境变量

写在真正的环境变量里，或者 `server/.env` 里，都认。

### 地基的（`app/core/config.py`，`from app.core.config import settings`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATABASE_URL` | `sqlite+pysqlite:///./data/rtqen.db` | 正式用 `postgresql+psycopg://用户:口令@主机:5432/库`（写 `postgresql://` 也认） |
| `DB_AUTO_CREATE` | `true` | 启动时建表 |
| `JWT_SIGNING_KEY` | 开发默认值 | 必须换，至少 32 字节；确实是本机开发才设 `JWT_ALLOW_INSECURE_DEV_KEY=true`（接口说明 `/docs`、`/redoc`、`/openapi.json` 也只在这时候有） |
| `JWT_LIFETIME_MINUTES` | `480` | 库里 `auth.jwt_lifetime_minutes` 有值就按库里的 |
| `SEED_ADMIN_USERNAME` / `SEED_ADMIN_PASSWORD` | `admin` / `Admin@12345` | 只在第一次初始化时用。**不能为空，也不能是这个公开的默认值**（除非开着 `JWT_ALLOW_INSECURE_DEV_KEY`），不然启动直接报错 |
| `SEED_COMPANY_CODE` / `SEED_COMPANY_NAME` / `SEED_COMPANY_SHORT_NAME` | `HT` / 上海霍桐实验仪器有限公司 / 上海霍桐 | 同上 |
| `SEED_CONFIG` | `{}` | 第一次初始化时写进 `sys_config` 的配置，JSON，如 `{"app.drive_only":"off"}` |
| `BLOCKED_CLIENT_NETS` | 空 | 从这些网段来的请求一律 403，逗号分开（compose 里填的是跑代码的容器、内置浏览器、其余工具那三张网） |
| `TOOL_TOKEN_KEY` / `TOOL_TOKEN_MINUTES` | 从 JWT 密钥派生 / `720` | 给 goose 调工具用的身份令牌。对话里发的跟着那次登录走：退出、被顶下线、口令被重置就作废；后台自己发起的不绑登录 |
| `RAGFLOW_URL` / `RAGFLOW_API_KEY` | 空 | 空着用内存里的假知识库 |
| `FILES_ROOT` | 空（= `./data/files`） | 原件、头像存在本机磁盘的哪个目录。代码里取 `settings.files_dir` |
| `NODE_IS_HEADQUARTERS` | 没配（= 不是） | 是不是「总部」那一套；不是总部的不能往共享库里写。代码里取 `settings.is_headquarters` |
| `KB_SYNC_SECONDS` | `15` | 后台每隔几秒去知识库问一遍进度；`0` 不跑 |
| `SEARXNG_URL` | 空 | 联网搜索用的 SearXNG 地址。填了就盖过系统设置里的 `assistant.searx_url`；都没有时用 `http://searxng:8080` |
| `DWSIM_TOKEN` | 空 | 流程模拟（DWSIM）服务的口令，和那边的要一致。代码里取 `settings.dwsim_token_value` |
| `DINGTALK_APP_KEY` / `DINGTALK_APP_SECRET` | 空 | 钉钉同步组织架构用；不进数据库、不进日志 |
| `PASSWORD_ITERATIONS` | `210000` | 新算口令哈希的迭代数（测试里调成 1000） |
| `AUDIT_STRICT` | `false` | 操作记录写不进去时是否直接报错（测试里开着） |

`FILES_ROOT`、`NODE_IS_HEADQUARTERS` 故意不写死默认值：没配时资料、组织两块取的时候会再看一眼环境变量（测试里临时改它们要管用）。
来访地址（操作记录里的 IP）信谁传来的 `X-Forwarded-For`，由 uvicorn 自己的环境变量 `FORWARDED_ALLOW_IPS` 定（默认只信本机，能写网段；compose 里设成界面那张网）。
代码里要来访地址一律用 `client_ip(request)`，不要自己读 `X-Real-IP` 这类头：直接连到后端的（跑代码的容器）想写什么写什么。

新代码不要自己读 `os.environ`，用 `settings.files_dir`、`settings.is_headquarters`、`settings.kb_sync_seconds`、
`settings.searxng_url`、`settings.dingtalk_app_key` / `settings.dingtalk_app_secret`。

### 接 goose 的（`app/goose/settings.py`，`from app.goose.settings import goose_settings`）

这一组单独放，没有并进地基的配置。

| 变量 | 默认 | 说明 |
|---|---|---|
| `GOOSE_BIN` | 自动找 | goose 程序的路径。不给就依次找：PATH 里的 goose、仓库里 `spike/goose` 装的那份 |
| `GOOSE_ROOT` | `./data/goose` | 每人一份的数据放哪：`<这里>/<账号编号>/root`（goose 自己的数据）和 `/work`（工作文件夹） |
| `GOOSE_RUNNER` | `local` | `local` = 本机进程；`docker` = 每人一个容器（没在真的 Docker 上跑过；它自己的设置见下面） |
| `GOOSE_PROVIDER` | `openai` | 公司模型按 OpenAI 兼容接口接 |
| `OPENAI_HOST` / `OPENAI_API_KEY` | 空 | 公司模型的地址（如 `http://10.0.0.5:8000`）和密钥。这两项和下面的模型名是默认值，系统设置里 `model.chat.*` 填过的盖过它们（`app/goose/model.py`） |
| `GOOSE_MODEL` | 空 | 模型名 |
| `GOOSE_CONTEXT_LIMIT` | `1000000` | 模型一次能装多少（goose 默认当 12.8 万） |
| `GOOSE_MODE` | `auto` | `auto` 工具不用问；`approve` 每个工具都问用户；`smart_approve` 只问敏感的 |
| `GOOSE_IDLE_MINUTES` | `30` | 一个人这么久没用，他那份 goose 就关掉 |
| `GOOSE_START_TIMEOUT` | `30` | 等 goose 起来最多几秒 |
| `GOOSE_TOOL_TIMEOUT` | `3600` | 我们自己的工具一次最多跑几秒（goose 自己的默认是 300，到点就掐，做 PPT 不够） |
| `GOOSE_DEVELOPER_TOOLS` | 空 | goose 自带的「跑命令、写文件」开哪几个，逗号隔开（如 `shell,write`）。空着就不开。**要 `GOOSE_RUNNER=docker`**，不然启动直接报错（开着 `JWT_ALLOW_INSECURE_DEV_KEY` 的本机开发除外） |
| `STEWARD_MCP_URL` | `http://127.0.0.1:8290/mcp` | 我们自己的工具对 goose 的地址。后端不听在 8290（容器里是 8080）就必须配 |
| `SKILLS_DIR` | 仓库根的 `skills/` | 系统自带的技能和每条对话都要守的规矩（`_system/规矩.md`）放哪。镜像里是 `/app/skills` |
| `LOCAL_GOOSE_DIR` | `/app/goose-client` | 给同事电脑下载的 goose 程序包放哪（`deploy/goose-client` 里的脚本取来的） |
| `CHAT_MAX_RUNNING` | `6` | 同时在答的对话最多几路（多的排队），免得把模型打满 |
| `CHAT_ASK_MINUTES` | `30` | 助手停下来问「让不让用这个工具」，这么久没人答就当不同意、这一轮结束 |

`GOOSE_RUNNER=docker` 时另有一组 `GOOSE_DOCKER_*`（`app/goose/docker_runner.py` 的 `docker_settings`），都有默认值，一般只动网段：

| 变量 | 默认 | 说明 |
|---|---|---|
| `GOOSE_DOCKER_IMAGE` | `rtqen-goose-user` | 每个人的容器用的镜像（`deploy/goose-user`） |
| `GOOSE_DOCKER_ISOLATION` | `per-user` | 每人一张网；`shared` = 共用一张（不推荐） |
| `GOOSE_DOCKER_POOL` / `GOOSE_DOCKER_POOL_PREFIX` | `10.213.0.0/16` / `28` | 各人的网段从哪一大段里切、每块多大 |
| `GOOSE_DOCKER_NETWORK` / `GOOSE_DOCKER_SUBNET` | `rtqen-goose` / 空 | 网的名字（每人一张时是前缀）；共用一张时的网段 |
| `GOOSE_DOCKER_GATEWAY` | `isolated` | 各人的网不给服务器这一头留地址，要 Docker 28 以上；`nat` = 留着，要另加防火墙规则 |
| `GOOSE_DOCKER_BACKEND` | 空（按主机名找） | 后端自己这个容器叫什么 |
| `GOOSE_DOCKER_MEMORY` / `_CPUS` / `_PIDS` / `_TMP_MB` | `2g` / `1.5` / `256` / `256` | 每个容器的上限 |
| `GOOSE_DOCKER_MODEL` | `proxy` | 模型经后端转；`direct` = 真的地址和密钥直接给容器 |
| `GOOSE_DOCKER_STOP_ON_SHUTDOWN` | `true` | 后端退出时把容器都停掉 |
| `GOOSE_DOCKER_HOST` | 空 | Docker 在哪 |

注意：老系统「只开资料夹」（`app.drive_only`）默认是开的，这里照旧。开着时普通员工只剩上传资料和后台管理的权限，不能聊天。要开放就在 `SEED_CONFIG` 或系统设置里关掉。

## 依赖（`pyproject.toml`）

各块只用这里已有的；确实缺的不要自己加，告诉管地基的人。

| 库 | 干什么用 |
|---|---|
| fastapi / uvicorn / python-multipart | 接口、上传 |
| sqlalchemy / psycopg | 数据库 |
| pydantic-settings / pyjwt | 配置、登录令牌 |
| httpx / websockets | 调别的服务、连 goose |
| mcp | 给 goose 用的工具入口 |
| openpyxl | 读写 .xlsx（价格表也是它。老的 .xls 不读：老系统就是让人另存成 .xlsx 再传，所以没加 xlrd） |
| python-docx / python-pptx / pypdf | 读写 Word、PPT，读 PDF（没加 pdfplumber，pypdf 够用） |
| pillow | 图片 |
| lxml | 整份翻译 Office 文件时改里面的 XML |
| docker | Docker 的 Python 库，「每人一个容器」那种 goose 管理用 |
| 开发用：pytest、pytest-asyncio、anyio、ruff | |

## 新加一块怎么挂上来（不用改 `app/main.py`）

在 `app/modules/<块>/` 下放这些文件，启动时自动收：

| 文件 | 要有什么 |
|---|---|
| `models.py` | 表（继承 `app.core.db.Base`），建表前自动引入 |
| `router.py` | `router`（一个 `APIRouter`）和/或 `routers`（一组）。地址自己写全（`prefix="/api/xxx"`） |
| `seed.py`（可选） | `seed(db)`：启动时跑，要能反复跑。可选 `ORDER`（小的先跑，默认 100；账号是 0） |
| `tools.py`（可选） | 这块给 goose 用的工具，用 `@tool` 登记（见下面「工具」）。挂 `/mcp` 之前自动引入 |
| `middleware.py`（可选） | `install(app)`，在里面 `app.add_middleware(...)`。建应用时调；后加的套在更外面。不要在启动钩子里去包 `app.middleware_stack` |

`router.py` 里如果有 `on_startup(app)`、`on_shutdown(app)`（普通函数或 async）或 `lifespan(app)`（async 上下文管理器），启停时会调。
要接到别的块上的事（登记审批、登记监听……）放在 `on_startup` 里做，不要在引入时做：各块引入的先后不保证。

`app/goose` 和 `app/tools` 这两个包也一样收：

| 文件 | 要有什么 |
|---|---|
| `models.py` / `seed.py` | 和各块的一样（工具那块的 `tool_conv`、`tool_conv_item` 两张表就是这样和别的表一起建的） |
| `startup.py` | 只放启停钩子（`on_startup` / `on_shutdown` / `lifespan`），没有接口要挂时用 |
| `router.py` | `router` / `routers`，也可以带启停钩子 |
| `server.py` | `mount(app)`（`app/tools/server.py` 用它把工具挂在 `/mcp`），也可以带启停钩子 |
| `app/tools/*_tools.py` | 名字以 `_tools` 结尾的文件自动引入，新加工具不用改 `server.py` |

顺序：引入全部 `models.py` → 建表 → 跑 `seed` → 挂各块的接口 → 引入工具文件 → `app/goose` 的 startup / router / server → `app/tools` 的 → 各包的 `middleware.py`。
没写的文件不碍事；写了但引入时报错的会直接报出来。

## 地基给了什么（`app/core`）

```python
from app.core.config import settings
from app.core.db import Base, get_db, session_scope, JSONType, UtcDateTime, utcnow, new_id, strip_nul
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.core.deps import CurrentUser, current_user, require_permission, require_any_permission, deny
from app.core.audit import write_audit
from app.core.identity import issue_tool_token, verify_tool_token, user_from_tool_token
from app.core.kb_gateway import KbGateway, Chunk, KbDocStatus, get_kb_gateway, match_metadata
from app.core import runtime_config          # get_str / get_int / set_value / register_defaults
from app.core.security import hash_password, verify_password, issue_jwt, decode_jwt
from app.modules.accounts.models import AppUser, Role, Company, Department, Position, UserTerminal, SysConfig, AuditLog
from app.modules.accounts.permissions import PermissionKeys, RoleCodes, Classification, UserKind, AuditResult
```

几条要记住的：

- **数据库会话不自动提交。** 接口里 `db: Session = Depends(get_db)`，改完自己 `db.commit()`。请求之外用 `with session_scope() as db:`（正常结束自动提交）。
- **不要捏着连接等。** 认完人、开始往外发回答时，连接会自动还回池里（`ReleaseDbMiddleware`）。`async` 的接口、后台任务要等模型、等外面的服务时，先结束手里的会话再等。连接池最多 60 个。
- **表**：主键用 `Uuid` + `default=new_id`；时间列用 `UtcDateTime`（读出来一律带 UTC 时区）；JSON 列用 `JSONType`；枚举存首字母大写的字符串。表名列名照老库。
- **出错**：`raise ApiError.rule("CODE", "给人看的话")`（422）、`ApiError.forbidden(...)`（403）、`ApiError.not_found(...)`（404）、`ApiError.not_ready(...)`（501，还没做的）。要多带字段：`ApiError(401, "CODE", "话", signup={...})`。返回一律是 `{"code","message"}`。
- **字段名**：请求体的模型继承 `CamelModel`（Python 里写 `display_name`，对外是 `displayName`）。返回值直接给 camelCase 的字典就行。
- **当前是谁**：`me: CurrentUser = Depends(current_user)`；要权限用 `Depends(require_permission("user.manage"))`（没有 → 403 `FORBIDDEN` 并记一条 `authz.denied`）。`CurrentUser` 有：`id`、`username`、`display_name`、`role_code`、`role_id`、`company_id`、`permissions`、`classifications`、`kind`、`customer_no`、`department_id`、`department`、`ip`、`terminal_id`、`drive_only`，以及 `has(key)`、`can_see(密级)`。匿名接口不要挂这两个依赖。
- **操作记录**：`write_audit("doc.upload", user=me, target_type="document", target_id=doc.id, detail={...})`。它单独开连接写，业务回滚也不丢。**调它之前先 `db.commit()`**（或者这个请求还没写过库）：PostgreSQL 上无所谓，SQLite（测试）同一时刻只让一个连接写，业务里有没提交的写时它写不进去，测试会直接报错。
- **空字符**：写库前自动去掉字符串和 JSON 里的 0x00，不用自己管。
- **运行参数**（`sys_config`）：`runtime_config.get_str(db, "键", "默认")`；自己这块的默认值用 `runtime_config.register_defaults({...})` 登记。
- **工具里认人**：`me = user_from_tool_token(db, 请求头里的 Authorization)`，不过会抛 401 的 `ApiError`。权限按当下库里的算；令牌里记的会话编号是 **我们自己的对话编号**（`qa_session.id`），不是 goose 那边的会话编号，在 `me.extra["session_id"]`（老键名 `me.extra["goose_session_id"]` 还留着，值一样）。要拿到这条对话，用 `app.modules.chat.service.session_for_tool(db, me)`，不要自己拿它去查。
- **知识库**：`kb: KbGateway = Depends(get_kb_gateway)`。真实现在 `app/ragflow/client.py`（`RagflowGateway(base_url=..., api_key=...)`），配了 `RAGFLOW_URL` 才用；没配就是内存里的假知识库。方法：
  - `ensure_dataset(key, name) -> dataset_id`（没有就建）、`find_dataset(key) -> dataset_id 或 None`（只找不建，查东西时用它）、`list_datasets() -> [{"id","name",…}]`
  - `upload_document(dataset_id, filename, data, meta) -> doc_id`、`parse(dataset_id, doc_ids)`、`status(dataset_id, doc_id) -> KbDocStatus(state, progress, message, chunk_count, enabled)`（`state` 是 `pending` / `running` / `done` / `failed`）、`set_enabled(dataset_id, doc_id, enabled)`、`delete_document(dataset_id, doc_id)`
  - `retrieve(question, dataset_ids, document_ids=None, top_k=8, *, metadata_condition=None) -> [Chunk]`。`document_ids` 给空列表 = 一份都不许查。`metadata_condition` 按上传时的 `meta` 再筛，写法和 RAGFlow 一样：`{"logic": "and", "conditions": [{"name": "level", "comparison_operator": "=", "value": "Internal"}]}`
  - `list_chunks(dataset_id, doc_id, page=1, page_size=100) -> (这一页的分块, 一共多少块)`，按原文顺序
  - `fetch_image(image_id) -> (图片字节, 类型)`：代取分块配图。`Chunk.image_url` 是知识库那边的地址，要带密钥，**不能直接给浏览器**；界面看图走 `GET /api/files/{文件编号}/images/{image_id}`（`app/modules/documents/kbview.py`，先核权限、再核这张图确实是这份文件的）
  - `Chunk` 有：`doc_id`、`doc_name`、`text`、`page`、`score`、`image_url`、`chunk_id`、`dataset_id`、`image_id`
  - 东西不存在时假的抛 `KeyError`，真的抛 `app.ragflow.client.RagflowError`，两种都要接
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
| `kb` | 内存里的假知识库（每个用例清空）。`kb.ensure_dataset(key, name)`、`kb.add_text(dataset_id, "文件名", "内容", meta)` 一步放进解析好的文件（空行分段，`\f` 分页）；`kb.add_image(字节, "image/png", doc_id=..., chunk_index=0)` 给某一段挂配图；也可以直接看 `kb.datasets`、`kb.docs`、`kb.images` |
| `set_config` | `set_config("app.drive_only", "on")` 改一项运行参数 |
| `audit_rows` | `audit_rows("authz.denied")` / `audit_rows(username="zhang")` → 操作记录列表 |

每个用例一个 SQLite **内存库**，快，但它是整张表上锁，两个连接撞上时当场报 `database table is locked`，不会等（真的数据库会等）。
所以后台线程和请求会同时碰库的测试要用**临时文件里的库**：用到 `live`、`chat_as` 的自动换，别的（比如 `with TestClient(app)` 起着后台循环去轮询）自己标 `@pytest.mark.file_db`。

### 在 PostgreSQL 上跑

正式用的是 PostgreSQL，改了查询、锁、事务、表结构的，交之前加 `--pg` 再跑一遍。程序来自开发依赖 `pgserver`（不用装系统软件、不用 Docker）；
也可以用现成的服务器：`TEST_DATABASE_URL=postgresql://用户:口令@主机:5432/postgres`（账号要能建库）。实现在 `tests/dbs.py`。

- 每个用例一个全新的库，从只有表的样板库复制；`file_db` 在这里没有区别。
- 等锁超过 8 秒报错；用例做完还有没收尾的事务，算没过。
- `@pytest.mark.pg_only`：只在 PostgreSQL 上测的（并发撞号、锁、真的备份恢复、从老系统的库搬数据），在 `tests/core/test_pg.py`；`sqlite_only` 反过来。
- SQLite 上过、PostgreSQL 上会错的，常见的有：`with_for_update()` 碰上自动带出来的外连接（要写 `of=那张表`）、`LIKE` 分大小写、
  空值排序的先后相反、超长和过大的数存不下、jsonb 不保留键的先后、一条语句出错后整个事务要先回滚。
不要在测试里接住 `OperationalError` 重来：文件库上还报锁，就是代码真有毛病。

常量：`from tests.conftest import ADMIN_USERNAME, ADMIN_PASSWORD, DEFAULT_PASSWORD`。

测试开头会把 `FILES_ROOT`、`NODE_IS_HEADQUARTERS`、`SEARXNG_URL`、`DINGTALK_APP_KEY`、`DINGTALK_APP_SECRET` 清空（开发机上自己配的不带进测试）；
用例里要用就 `monkeypatch.setenv(...)`，或者 `monkeypatch.setattr(settings, "files_root", ...)`。

```python
def test_only_purchasing_sees_prices(auth_client):
    assert auth_client(role="purchasing").get("/api/prices").status_code == 200
    assert auth_client(role="aftersales").get("/api/prices").status_code == 403
```

要连本机 goose 的测试标 `@pytest.mark.goose`，没装 goose 时自动跳过。

各块自己的 fixture 写在 `tests/<块>/conftest.py` 里，**只在那个文件夹下的测试里能用**。别的文件夹要用，照着在自己的 conftest 里写一份（或者 `from tests.documents.conftest import upload_admin` 这样引普通函数）：

| 在哪 | 有什么 |
|---|---|
| `tests/org/conftest.py` | 自动生效：`FILES_ROOT` 指到临时目录、钉钉密钥清掉。`make_dept("售前部", parent=上级部门, head=主管账号)`、`put_in_dept(user, dept)` |
| `tests/documents/conftest.py` | `files_root`（临时目录）、`kbs`（启动时放好的三个库：`{"Private","Public","Shared"}` → 编号）、`make_dept`、`set_head`、`other_company`、`org`（一套部门和人）、`me_of(user) -> CurrentUser`；普通函数 `upload_mine`、`upload_admin`、`approve`、`search`、`found_ids`、`doc_row`、`download_status`、`into_drive` |
| `tests/chat/conftest.py` | `fake_goose`（假的 goose 管理，不起进程）、`chat_as(role=..., permissions=[...])`、`chat`（有 `qa.internal` 的人）；普通函数 `ask(client, "问题", session_id=None) -> [(事件名, 内容)]` |
| `tests/tools/conftest.py` | `run_tool(user, "calculate", {"expression": "1+1"}, session="s1")` 不经网络直接调一个工具；`tool_token(user, session_id)`；`live`（真起一个后端）、`mcp`（官方库的客户端连 `/mcp`）；普通函数 `text_of(result)`、`rtqen(result)` |
| `tests/goose/conftest.py` | `fake_services`（假模型 + 假工具服务）、`live`（真起后端 + 真 goose），都要本机装了 goose |
| `tests/ragflow/fake_ragflow.py` | `FakeRagflow(key)`：照 RAGFlow 接口说明写的假服务，配 `httpx.MockTransport` 用 |

## 现在有哪些块

### 账号（`app/modules/accounts`）

- `POST /api/auth/login`、`POST /api/auth/logout`、`GET /api/auth/me`、`POST /api/auth/change-password`
- `GET/POST /api/roles`、`PUT /api/roles/{id}`
- `GET/POST /api/users`、`POST /api/users/{id}/role`、`/deactivate`、`/reactivate`、`/reset-password`、`POST /api/users/deactivate-batch`、`GET /api/users/{id}/audit-export`、`POST /api/users/{id}/terminals`、`DELETE /api/users/terminals/{绑定编号}`
- 口子：`app.modules.accounts.service.register_signup_lookup(fn)`（登录时查「自己注册的」，组织那块已经登记了）

### 组织（`app/modules/org`）

- 接口前缀：`/api/auth`（`options`、`positions`、`signup`）、`/api/signups`、`/api/departments`（含 `sync-dingtalk`、表格导入）、`/api/positions`、`/api/approvals`、`/api/profile`、`/api/avatars/{编号}`、`/api/audit`（查询和导出）、`/api/config`（运行设置）
- 别的块常用的：
  - `app.modules.org.service.scope_of(db, me)` → 这个人管得到谁（`.covers(用户编号)`）；`approver_for(db, me, user_id=None)` → 该谁来审；`is_head(db, user_id)`；`customer_names(db, me)`
  - `app.modules.org.config_keys.register_keys(keys, numeric=[...], choices={...})`：登记自己这块的系统设置键，设置页才收（用 `runtime_config.register_defaults` 登记过默认值的键自动认识）
- 口子（`app.modules.org.hooks`，在自己的 `on_startup` 里登记）：
  - `register_file_review(pending=, approve=, reject=, history=)`：文件审批。资料那块已经登记了
  - `register_customer_directory(names=, add=, rename=)`：客户名单。词表那块已经登记了

### 资料（`app/modules/documents`）

- 接口前缀：`/api/kbs`（资料库）、`/api/documents`（上传、清单、审核 `review/*`、撤回、换新版、`{id}/share` 设谁能查：全公司或指定部门、`{id}/chunks` 看解析出来的分块）、`/api/files`（下载、`{id}/images` 看配图）、`/api/my-files`（我传的）、`/api/publish`（对外发布）、`/api/retrieve`（查资料）
- 上传只收「放哪个库」「密级」两样（已定不做那一大张信息表）；改分块（改字、合并、拆开）没有做，分块在知识库那边只能看
- `app.modules.documents.wiring.wire()`：启动时（这块的 `on_startup`）把两件事接上——给组织那块登记文件审批、把工具那块查资料的范围换成按密级 / 公司 / 部门 / 审核状态算的真实现。
  **测试里要用到这两样接好的样子，得自己调 `wiring.wire()`，用完 `wiring.unwire()`**（`TestClient(app)` 不用 `with` 时启停钩子不会跑）
- 别的块常用的：`app.modules.documents.access`：`allowed_scope(db, user, kb_ids=None)` → `(资料库编号, 文件编号或 None, 每条再核一遍的函数)`、`can_read(db, user, document)`、`read_deny_reason(...)`、`download_deny_reason(me, doc, kb)`、`Access(db, user)`；`app.modules.documents.storage`：`get_storage()` → `FileStorage`（`save` / `open` / `delete`，键是 `2025/09/<编号>_原名`）
- 后台每 `KB_SYNC_SECONDS` 秒对一次知识库进度（`kbsync.sync_once`）

### 对话（`app/modules/chat` + `app/goose`）

- `POST /api/chat/completions`（SSE）、`POST /api/chat/stop`、`GET /api/chat/pending`、`POST /api/chat/answer`
- `GET /api/qa-sessions`、`POST /api/qa-sessions/hide`、`GET/PUT/PATCH/DELETE /api/qa-sessions/{id}`、`PUT …/{id}/project`、`GET …/{id}/timeline`、`PUT …/{id}/blocks/{draft}`、`GET …/{id}/blocks/{draft}/history`、`POST /api/qa-sessions/messages/{id}/feedback`
- `app/goose`：`runner.py`（每人一份 goose 的启停：本机进程）、`model.py`（用哪个模型：系统设置填过的盖过环境变量；改了以后没在答的那一份下次用时重起，老对话重开时也换；`model.chat.max_tokens` 不传给 goose）、`docker_runner.py`（每人一个容器）、`acp.py`（连 goose）、`translate.py`（goose 的事件 → 聊天页的事件）、`settings.py`
- 口子（`app.modules.chat.service`，在自己的 `on_startup` 里登记）：
  - `register_prompt_context(fn)`：`fn(db, me, session, body) -> str | None`，每一问发给 goose 之前附几句给模型看的说明（附件清单、项目资料、记忆……）
  - `register_project_check(fn)`：`fn(db, me, project_id) -> bool`，这个项目是不是本人的、还没归档
  - `register_feedback_listener(fn)`：`fn(db, me, message, helpful, reason, comment, notify)`，有人点了「有帮助 / 没帮上」
  - `register_turn_listener(fn)`：`fn(me, 对话编号)`，用户每发一句、交给 goose 之前
  - `register_answer_listener(fn)`：`fn(db, me, message, info)`，一轮答完存好的时候（`info` 是 `AnswerInfo`）
  - `register_turn_end_listener(fn)`：`fn(对话编号)`，一轮不管怎么结束的（答完、喊停、出错、停下来问用户）都叫
  - `register_workdir_prep(fn)`：`fn(db, me, session, body, cwd)`，每一问之前往对话的工作文件夹里放东西（技能和规矩用它）
  - `session_for_tool(db, me)`：工具里拿到「现在在哪条对话里」；`app.modules.chat.turns.turn_context(session_id)`：这一问带的设置
  - `app.goose.translate.register_tool_labels({"price_search": "查价格"})`：工具在界面上显示的名字（用 `@tool(label=...)` 登记的工具自动带上，不用再调）

- 两种「停下来问用户」，界面上都是一张能点的卡（`ask`）：goose 问让不让用工具（`GOOSE_MODE=approve`，goose 挂着等回话），和工具自己要问（`ToolOutcome.ask`，如 `ask_user`；这一轮停掉，用户的回答是下一问）。goose 一次问几件的话排队，答完一张出下一张

### 本机助手（`app/modules/local_goose`）

goose 跑在同事自己的电脑上，后端照旧管对话、权限、记录。三边怎么说好的在 `docs/本机助手接口.md`，改之前先看它。

- `GET /api/local-goose/link`（WebSocket，客户端主动连）、`POST /api/local-goose/model/v1/chat/completions`、`/api/local-goose/mcp`、`GET /api/local-goose/package/{version}/{platform}`
- `link.py`：一根线（`LocalLink`）、线那头的 goose（`LocalGoose`，用法和 `GooseInstance` 一样）、现在连着的线（`links`，只在内存里：**后端只能跑一个进程**，对话本来也是这样）；`gate.py`：每次都问的把关、确认卡、没问过就跑了的发现；`files.py`：把规矩和技能送过去；`service.py`：开始作答之前先查那台电脑能不能用
- 对话接口多的：`completions` 可以带 `local: {deviceId}`（只在新对话里看）；清单、时间线、`meta` 事件带 `local`；`answer` 可以带 `askId`（卡片有 `action` 时必须带）
- 从头走到尾的检查在客户端那边：`client/tools/check-local.py`（真的客户端、真后端、真 goose、假模型）
- 换 goose 版本：`link.py` 的 `GOOSE_VERSION`、`deploy/goose-client/fetch_goose_client.py`、客户端的 `pins.go` 要一起换

`qa_session` 上多的三列（`local_device_id`、`local_device_name`、`local_folder`），已经建过库的启动时自己补上，不用手工加。

### 对话的附件、做出来的文件（`app/modules/attachments`）

- `/api/chat/attachments*`、`/api/chat/made-files*`（下载、PPT 每页预览图、三维模型的网格）
- 工具用 `app.modules.attachments.api`：`list_for_session`、`read_text`、`read_bytes`、`save_made_file`、`save_made_page`、`read_made_bytes`
- 口子：`attachments.router.register_mesh_builder(fn)`：三维模型转网格。工具那块（`app/tools/mesh.py`）已经登记了

### 对话项目、记忆、技能

- 对话项目（`chat_projects`）`/api/chat-projects*`。口子 `chat_projects.service.register_ledger_lookup(fn)`：按项目号查台账，台账那块已经登记了
- 记忆（`memory`）`/api/profile/memories*`；技能和智能体（`skills`）`/api/chat/skills`、`/api/skills*`、`/api/skill-store*`

### 资料夹（`app/modules/drive`）

- `/api/drive/*`（个人、共享、回收站、文件夹、桌面端同步）、`/api/sync/shared`（总部往公司下发共享库）
- 猜资料类型、设备、客户直接读词表那块；`drive.vocab.register_source` 只给测试用

### 业务和首页

| 块 | 接口前缀 | 别的块会用到的 |
|---|---|---|
| 价格表 `prices` | `/api/prices` | `wiring.py`：把概况接到后台首页、近况接到首页 |
| 项目台账 `projects` | `/api/projects` | `router.wire()`：接到对话项目、首页、出外网前隐去的词 |
| 词表 `vocab`、术语 `terms`、危化目录 `hazard` | `/api/vocab`、`/api/terms`、`/api/hazard-data` | 词表给客户名单和要隐去的词（全称、简称都算）；危化目录 `service.on_change(fn)` |
| 故障案例 `cases`、总部审核 `review` | `/api/cases`、`/api/review/cases`、`/api/sync/cases` | 后台每 `case.sync_seconds` 秒（系统设置，默认 120，0 = 不跑）和总部对一次；知识库的键 `fault-cases:<公司>`、`fault-cases-shared` |
| 客户、工单 `customer`，门户 `portal`，线索 `leads` | `/api/customer`、`/api/customer-devices`、`/api/tickets`、`/api/portal`、`/api/leads` | `customer.service.register_project_lookup(fn)`（没人登记时直接读台账） |
| 首页 `home`、后台首页 `admin_home`、统计 `stats` | `/api/home`、`/api/admin-home`、`/api/stats` | `home.service.register_candidates(fn)`、`admin_home.service.register_price_overview(fn)` |
| 发现 `discover`、学术 `academic`、文献任务 `lit_tasks` | `/api/discover`、`/api/academic`、`/api/lit-tasks` | `lit_tasks.oneshot.ask_model(账号, 话)`：后台问模型一句 |
| 答案质量 `quality` | `/api/quality` | `service.register_snapshot_counts(fn)` |
| 桌面端 `remote`、运维 `ops` | `/api/remote`、`/api/ops` | 通道把关是 `remote/middleware.py` 加的中间件 |

### 工具（`app/tools`，挂在 `/mcp`）

已有 36 个：查资料、读原文（`kb_tools.py`），计算和单位换算（`calc_tools.py`），联网搜索和开网页（`web_tools.py`），卡片（`card_tools.py`），请用户确认、缺项单、记忆（`ask_tools.py`），看附件、对比、翻译文件（`attach_tools.py`），查价格、估价、查项目（`biz_tools.py`），内置浏览器（`browser_tools.py`），化学品和危化品（`chem_tools.py`），看图、画图（`image_tools.py`），论文专利（`lit_tools.py`），做 PPT（`ppt_tools.py`），跑代码（`python_tools.py`），流程模拟（`sim_tools.py`），电脑助手（`pc_tools.py`），以及故障案例、文献任务自己块里的 `tools.py`。

每次调用由工具入口统一记一条操作记录 `qa.tool`（`{tool, ms, args}`），后台「助手工具」页和价格库的次数都数它，工具里不用再记。
参数里有私人或保密内容的（要用户确认的话、代码、写给别人看的正文、估算明细……），登记时写 `private=("参数名", …)`：这几项只记多少字、不记内容，模型自己多写的参数也一样。工具自己另外写操作记录时也不要写进原文。

新加一个工具：在 `app/tools/<名字>_tools.py` 或自己那块的 `app/modules/<块>/tools.py` 里写（两处都自动引入）：

```python
from app.tools.base import ToolContext, ToolOutcome, ToolProblem, obj, string, tool

@tool("price_search", label="查价格", description="……给模型看的说明……",
      schema=obj({"query": string("要查的东西")}, "query"),
      allowed=lambda me, db: me.has("price.view"),   # 不能用的人连清单里都看不到
      config_key="price_search", read_only=True)
def price_search(ctx: ToolContext, args: dict) -> ToolOutcome:
    # ctx.me（CurrentUser，权限按当下库里的）、ctx.db、ctx.kb、ctx.conv（这条对话的引用编号表）、ctx.progress(done, total, "正在…")
    if not args["query"].strip():
        raise ToolProblem("query 不能是空的")          # 话给模型看，让它改了再调
    return ToolOutcome(text="给模型看的文字，带 [1] 这样的引用编号", summary="找到 3 条", cards=[...], sources=[...])
```

`ToolOutcome` 还有：`label` / `detail`（改这一步显示的名字、说明）、`ask`（停下来问用户的问题卡，给了这一轮就停）、`events`（另外发给界面的事件，形状见 `app/goose/translate.py` 开头）。
`ctx.conv.turn.memo` 放这一轮里的临时东西，`ctx.conv.memo` 放整条对话的（都只在内存里）。做好的文件用 `app/tools/files.py` 交，`tool_made_file` 表里记一笔。

- 别的口子：
  - `app.tools.access.install(allowed_scope=, describe_chunk=, locate_document=)`：换掉查资料范围的默认实现。资料那块已经换了
  - `app.tools.outbound.register_sensitive_terms(fn)`：`fn(db, user) -> (客户名列表, 项目编号列表)`，这些词出外网前隐去。项目、词表两块已经登记了
  - `app.tools.registry.registry`：每条对话的引用编号表（`ctx.conv` 就是它里面的一份）；存在 `tool_conv`、`tool_conv_item` 两张表里
  - `app.tools.outbound.PublicTransport()`：自己开 `httpx.Client` 连外网的（论文库、期刊官网、天气、头像）用它当 `transport`，并写 `trust_env=False`。只连公网、钉死连核过的地址，每一跳跳转都重新核；不让连的抛 `httpx.ConnectError`
- 工具和后台要自己问公司模型时，地址、模型名、密钥从 `app.goose.model.current_model(db)` 取（或用 `app/tools/services.py` 的 `model_chat`），不要直接读 `goose_settings`：系统设置里换了模型要一起换
- 看图的三个工具（`view_image`、`ocr_image`、`browser_look`）另外要系统设置 `vision.enabled` 为 true，默认关
- 系统设置里每个工具一个开关：`assistant.tool.<config_key>`（on/off）和 `assistant.tool.<config_key>.roles`

### 接 RAGFlow（`app/ragflow`）

`client.py`：`RagflowGateway`，就是 `KbGateway` 的真实现；分块是 `RagChunk`（比地基的 `Chunk` 多带 `positions`、`highlight`、`metadata` 等）。只对着假 RAGFlow 测过，没连过真的。

资料库的编号记在内存里。有人在 RAGFlow 那边把库删了：往里写的那一次报错，同时发现库没了就把记着的编号忘掉，下一次 `ensure_dataset` 重建；文件由后台重试时重新传。
