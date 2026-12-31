"""测试用哪种库。平时是 SQLite 内存库；要在真的 PostgreSQL 上跑：

    uv run pytest -q -n 3 --dist loadfile --pg            # 用 pgserver 包里带的 PostgreSQL 16，本机临时起一个，跑完关掉删掉
    TEST_DATABASE_URL=postgresql://用户:口令@主机:5432/postgres uv run pytest …    # 用现成的服务器（账号要能建库）

PostgreSQL 上每个用例一个全新的库：每个测试进程先建一个只有表的样板库，用例从它复制（几十毫秒），用完删掉。

和正式环境不同的几处，都是为了更容易逮到毛病：

- 临时起的那个服务器时区设成上海：漏了换时区的地方会差 8 小时；
- 等锁最多 8 秒就报错：自己的两个连接互相等的时候 PostgreSQL 认不出来，正式环境会一直卡着；
- 用例做完还有没收尾的事务就算没过（见 conftest 的 ``app``）。
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

ENV = "TEST_DATABASE_URL"
ON_PG = bool(os.environ.get(ENV))

_server: tuple[Path, Path] | None = None      # (pg_ctl, 放数据的临时目录)，只有起它的那个进程有
_template: str | None = None
_used: list[str] = []


# ── 起、停临时的服务器 ───────────────────────────────────

def configure(config) -> None:  # noqa: ANN001
    global ON_PG
    if hasattr(config, "workerinput"):         # -n 分出来的进程：地址从环境变量接过来了
        return
    if config.getoption("--pg") and not os.environ.get(ENV):
        os.environ[ENV] = _start_server()
    ON_PG = bool(os.environ.get(ENV))


def unconfigure(config) -> None:  # noqa: ANN001
    global _server, _template
    drop_used()
    if _template is not None:
        _admin(f'DROP DATABASE IF EXISTS "{_template}" WITH (FORCE)')
        _template = None
    if _server is not None:
        pg_ctl, root = _server
        subprocess.run([pg_ctl, "-D", root / "data", "-m", "immediate", "-w", "stop"], capture_output=True, check=False)
        shutil.rmtree(root, ignore_errors=True)
        _server = None
        os.environ.pop(ENV, None)


def _start_server() -> str:
    global _server
    try:
        import pgserver
    except ImportError as e:
        raise RuntimeError(f"没有装 pgserver（uv sync），或者这种机器没有它的包；请自己准备一个 PostgreSQL，用 {ENV} 指过去") from e
    bin_dir = Path(pgserver.__file__).parent / "pginstall" / "bin"
    root = Path(tempfile.mkdtemp(prefix="rtqen-pg-"))
    data = root / "data"
    init = [bin_dir / "initdb", "-D", data, "-U", "postgres", "-A", "trust", "-E", "UTF8", "--no-sync"]
    for locale in ("en_US.UTF-8", "C"):        # 正式环境的镜像是 en_US.utf8；本机没有这个语言环境就退到 C
        done = subprocess.run([*init, f"--locale={locale}"], capture_output=True, text=True, check=False)
        if done.returncode == 0:
            break
        shutil.rmtree(data, ignore_errors=True)
    else:
        raise RuntimeError("PostgreSQL 初始化失败：" + done.stderr)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with (data / "postgresql.conf").open("a", encoding="utf-8") as f:
        f.write(f"""
listen_addresses = '127.0.0.1'
port = {port}
unix_socket_directories = ''
max_connections = 300
fsync = off
synchronous_commit = off
full_page_writes = off
timezone = 'Asia/Shanghai'
lock_timeout = '8s'
""")
    pg_ctl = bin_dir / "pg_ctl"
    done = subprocess.run([pg_ctl, "-D", data, "-w", "-l", root / "log", "start"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, check=False)
    if done.returncode != 0:
        raise RuntimeError("PostgreSQL 起不来：" + (root / "log").read_text(encoding="utf-8", errors="replace")[-2000:])
    _server = (pg_ctl, root)
    return f"postgresql+psycopg://postgres@127.0.0.1:{port}/postgres"


# ── 每个用例的库 ─────────────────────────────────────────

def _url(database: str | None = None, *, driver: bool = True) -> str:
    from sqlalchemy.engine import make_url

    url = make_url(os.environ[ENV]).set(drivername="postgresql+psycopg" if driver else "postgresql")
    return (url.set(database=database) if database else url).render_as_string(hide_password=False)


def _admin(sql: str, params: tuple = ()) -> list[tuple]:
    import psycopg

    with psycopg.connect(_url(driver=False), autocommit=True) as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else []


def _template_name() -> str:
    global _template
    if _template is None:
        from app.core import db as core_db
        from app.main import import_models

        import_models()
        name = f"rtqen_t_{uuid.uuid4().hex[:12]}"
        _admin(f'CREATE DATABASE "{name}"')
        core_db.Base.metadata.create_all(core_db.init_engine(_url(name)))
        core_db.dispose_engine()
        _template = name
    return _template


def new_pg_database(*, empty: bool = False) -> str:
    """建一个新库，返回地址。``empty``：连表都不要。"""
    source = "template0" if empty else _template_name()
    name = f"rtqen_x_{uuid.uuid4().hex[:12]}"
    # 整个文件夹复制比默认的逐页写日志快
    _admin(f'CREATE DATABASE "{name}" TEMPLATE "{source}" STRATEGY file_copy')
    _used.append(name)
    return _url(name)


def init_fresh() -> None:
    """换成一个全新的库（SQLite 内存库，或者 PostgreSQL 上新建的一个）。"""
    from app.core import db as core_db

    core_db.init_engine(new_pg_database() if ON_PG else core_db.memory_url())


def drop_used() -> None:
    while _used:
        _admin(f'DROP DATABASE IF EXISTS "{_used.pop()}" WITH (FORCE)')


def open_transactions(wait: float = 2.0) -> list[str]:
    """用例的库上还有哪些没收尾的事务（只有 PostgreSQL 上查）。后台的活可能正好做到一半，等它一会儿。"""
    if not ON_PG or not _used:
        return []
    deadline = time.monotonic() + wait
    while True:
        rows = _admin("SELECT state, left(query, 200) FROM pg_stat_activity "
                      "WHERE datname = ANY(%s) AND state LIKE 'idle in transaction%%'", (list(_used),))
        if not rows or time.monotonic() > deadline:
            return [f"{state}: {query}" for state, query in rows]
        time.sleep(0.05)
