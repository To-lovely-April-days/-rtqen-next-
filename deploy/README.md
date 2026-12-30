# 部署新系统（rtqen-next）

**这里的文件和命令一样都没在服务器上跑过。** 写的这台电脑上没有 Docker，只做了三件事：检查了 `docker-compose.yml` 的格式、核对了 `.env.example` 没漏设置（有一个自动检查，见最后一节）、把「从清华源装 Python 依赖」那一步在本机试通了。镜像没构建过，容器没起过。所以每一步跑完请把屏幕上的结果贴回来，有问题当场改。

老系统不用停，两套可以同时跑。

## 会起什么、占哪些端口

| 容器 | 干什么 | 端口 |
|---|---|---|
| `rtqen-web-1` | 界面 | **8280**，同事在浏览器里打开的就是它 |
| `rtqen-server-1` | 管家后端（Python），goose 也在里面 | **8290**，默认只有服务器自己能连，排查问题用 |
| `rtqen-pg-1` | 数据库（PostgreSQL 16），新系统自己的库和数据卷 | 不对外开 |

和现有的都不重：老系统占 8080、8081、8082、8090、8091、8093；模型占 172.17.0.1 的 8000–8003；RAGFlow 占 8180、8143、9380、9381、1200、3306、9000、9001、6379、4222、8222。

数据放在两个 Docker 数据卷里：`rtqen_pgdata`（数据库）、`rtqen_server-data`（上传的文件、每个人的 goose 数据）。

## 步骤

### 1. 查端口有没有被占

```bash
ss -ltn | grep -E ':(8280|8290)\s'
```

什么都不输出 = 都空着，往下走。有输出就贴给我，我换端口。

### 2. 看 Docker 的版本

```bash
docker compose version
```

要 v2.17 或更新（构建后端镜像用到了 2.17 才有的写法）。更老的话贴给我。

### 3. 把代码放到服务器上

```bash
git clone https://github.com/To-lovely-April-days/-rtqen-next-.git /srv/rtqen-next
```

仓库是私有的，会问账号和令牌。服务器连不上 GitHub 的话：在自己电脑上下载仓库的 zip，传到服务器，解开后把文件夹改名成 `/srv/rtqen-next`。

```bash
cd /srv/rtqen-next/deploy && ls
```

应该能看到 `docker-compose.yml`、`goose-dist`、`goose-user`。**后面的命令都在 `/srv/rtqen-next/deploy` 里执行。**

### 4. 填设置

```bash
cp .env.example .env
```

生成数据库口令和登录密钥，直接填进去：

```bash
sed -i "s/^POSTGRES_PASSWORD=$/POSTGRES_PASSWORD=$(openssl rand -hex 24)/; s/^JWT_SIGNING_KEY=$/JWT_SIGNING_KEY=$(openssl rand -hex 32)/" .env
```

定系统管理员（账号 `admin`）的初始口令。把下面的「这里换成你定的口令」换掉再执行，口令里不要有 `/` 和 `&`：

```bash
sed -i 's/^SEED_ADMIN_PASSWORD=$/SEED_ADMIN_PASSWORD=这里换成你定的口令/' .env
```

检查三项都填上了：

```bash
grep -cE '^(POSTGRES_PASSWORD|JWT_SIGNING_KEY|SEED_ADMIN_PASSWORD)=.+' .env
```

输出 `3` 就对了。**这一步必须在第一次启动之前做完**：数据库口令和管理员口令是第一次启动时定下的，启动过再改 `.env` 不生效。

要知道的一点：沿用老系统的默认，「只开资料夹」是开着的，普通员工只能传资料、不能聊天。想一上来就开放聊天，在第一次启动之前执行下面这条；之后也可以在系统设置里改。

```bash
sed -i "s/^# SEED_CONFIG=/SEED_CONFIG=/" .env
```

核对模型的设置。`.env` 里「公司的模型」那一段已经按服务器现在的情况填好了三项（地址 `OPENAI_HOST`、模型名 `GOOSE_MODEL`、密钥 `OPENAI_API_KEY`），先看模型服务报的名字：

```bash
curl -s http://172.17.0.1:8000/v1/models
```

输出里 `"id"` 后面的就是模型名。再看 `.env` 里填的：

```bash
grep -E '^(OPENAI_HOST|GOOSE_MODEL|OPENAI_API_KEY)=' .env
```

`GOOSE_MODEL` 要和上面的 `"id"` 一字不差，不一样就用 `nano .env` 改。`OPENAI_HOST` 不要改成 `127.0.0.1` 或 `172.17.0.1`，也不要在后面加 `/v1`。这三项空着的话容器照样能起来、能登录，但每次对话都连不到模型。

`.env` 里其余的项都有默认值，不用动。里面有一项 `GOOSE_DEVELOPER_TOOLS`（让助手跑命令、写文件），**不要开**，原因写在那一行上面。

### 5. 检查部署文件能不能读

```bash
docker compose config --quiet && echo 好的
```

输出「好的」就往下走。报错就贴给我。

### 6. 构建镜像（要十几分钟，后台跑）

```bash
nohup docker compose build > build.log 2>&1 &
```

看进度：

```bash
tail -n 20 build.log
```

构建时要联网取这些东西，都走国内的源：

| 取什么 | 从哪 |
|---|---|
| 基础镜像（python、node、nginx） | docker.m.daocloud.io |
| Python 包 | 清华源 |
| 界面的 npm 包 | npmmirror |
| goose 的 Linux 程序（比较大，解开约 200 MB） | 先 npmmirror，不行再官方 npm 仓库 |
| pg_dump（备份数据库用） | 阿里云的 Debian 源 |

哪一步卡住或失败，把 `build.log` 最后 40 行贴给我。两种常见情况的办法：

- goose 下不动：看 `goose-dist/README.md`，把那个包先下好放进 `goose-dist/` 再构建。
- pg_dump 装不上：在 `.env` 里加一行 `WITH_PG_CLIENT=0` 再构建（先不带备份工具）。

确认两个镜像都在：

```bash
docker images | grep -E '^rtqen-(server|web) '
```

### 7. 启动

```bash
docker compose up -d
```

```bash
docker compose ps
```

三个容器都显示 `healthy` 才算起来了，第一次要等一分钟左右（后端要建表、放进初始的角色和管理员）。

没起来就看后端的日志：

```bash
docker compose logs --tail 50 server
```

在服务器上试一下后端通不通：

```bash
curl -s http://127.0.0.1:8290/healthz
```

应该输出 `{"ok":true}`。

再试一下界面这一层转不转得过去：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8280/api/auth/me
```

应该输出 `401`（没登录，被后端拒了，说明转过去了）。输出 `502` 或 `504` 是界面找不到后端，贴给我。

然后在公司电脑的浏览器里打开 `http://服务器地址:8280`，用 `admin` 和第 4 步定的口令登录。

从后端容器里试一下连不连得到模型：

```bash
docker compose exec server python -c "import os,urllib.request; print(urllib.request.urlopen(os.environ['OPENAI_HOST']+'/v1/models', timeout=5).read().decode()[:300])"
```

输出一段带模型名的文字就是通的。报 `KeyError` 是 `.env` 里没填 `OPENAI_HOST`；报连接被拒或超时，是容器连不到服务器本机的 8000 端口，把输出贴给我。

通了之后在界面里发一句话试试对话（如果没有在第 4 步开放聊天，普通员工的账号看不到对话，用 `admin` 试）。

改了 `.env` 里模型的设置之后，要让后端重新读：

```bash
docker compose up -d server
```

### 8. 接 RAGFlow（RAGFlow 装好之后）

不接也能启动，只是资料库是假的（存在内存里，重启就清空）。接法：编辑 `.env`，去掉 `RAGFLOW_URL` 和 `RAGFLOW_API_KEY` 两行行首的 `#`，填上密钥。

```bash
nano .env
```

改完让后端重新读设置：

```bash
docker compose up -d server
```

### 9. 工具容器（跑代码、导出 PDF、内置浏览器；可选）

直接用老系统已经构建好的三个镜像，先看在不在：

```bash
docker images | grep -E '^htagent-(sandbox|office|browser) '
```

三个都在的话：

```bash
docker compose --profile tools up -d
```

这是另起一份，不动老系统正在跑的那几个，会多占几个 G 内存。缺哪个镜像，就到老系统的仓库里把它构建出来（老系统的部署手册里有）。

后端在容器里用这些地址找它们：`http://sandbox:8000`、`http://office:3000`、`http://browser:8100`。

老系统另外两个工具容器（联网搜索 searxng、流程模拟 dwsim）这里还没接。联网搜索的地址以后在 `.env` 的 `SEARXNG_URL` 或系统设置里填。

### 10. 接钉钉（同步组织架构用；可选）

编辑 `.env`，去掉 `DINGTALK_APP_KEY` 和 `DINGTALK_APP_SECRET` 两行行首的 `#`，填上钉钉开放平台里那个企业内部应用的 AppKey 和 AppSecret（老系统用的那一对在老系统服务器上的 `compose.env` 里）。

```bash
nano .env
```

```bash
docker compose up -d server
```

不填的话「从钉钉同步」用不了，别的不受影响。

## 日常

更新到新版本（在 `/srv/rtqen-next` 里）：

```bash
git pull
```

```bash
cd /srv/rtqen-next/deploy && nohup docker compose build > build.log 2>&1 &
```

构建完（`tail -n 5 build.log` 看）再换上：

```bash
docker compose up -d
```

看日志：

```bash
docker compose logs --tail 100 -f server
```

重启后端：

```bash
docker compose restart server
```

全部停掉（数据还在）：

```bash
docker compose --profile tools down
```

备份数据库：

```bash
docker compose exec -T pg pg_dump -U rtqen -Fc rtqen > /srv/rtqen-next/rtqen-$(date +%F).dump
```

进数据库看：

```bash
docker compose exec pg psql -U rtqen rtqen
```

彻底删掉，**连数据一起删，找不回来**（只在确定不要这套数据时用）：

```bash
docker compose --profile tools down -v
```

## 几件要知道的事

- **后端只起一个进程。** 每个人的 goose 是后端自己管着的，起多个进程会各管各的。人多了要扩，得换成「每人一个容器」那种跑法（见 `goose-user/`，还没做）。
- **goose 现在跑在后端容器里面**，和后端同一个用户。所以网页版先只给它开我们自己的工具和技能，不开跑命令、写文件；那两样要等每人一个容器做好。
- **界面这一层的设置**（`web/nginx.conf.template`）：上传最大 512 MB；对话是一点点流回来的，所以关了缓冲、读超时放到一小时；把来访的地址传给后端，操作记录里的 IP 才是同事电脑的，不是 nginx 的。
- **8290 默认只绑在 127.0.0.1。** 要让别的机器直接连后端，在 `.env` 里设 `API_BIND=0.0.0.0`。那样的话操作记录里的 IP 可以被直接连 8290 的人伪造，没必要就不要开。
- **模型在哪配**：`.env` 里「公司的模型」那一段，核对办法在第 4 步、试通的办法在第 7 步。从容器里连服务器本机上的模型，地址要写 `http://host.docker.internal:8000`，不能写 `127.0.0.1`。
- **`.env` 里哪些不用管**：`GOOSE_BIN`、`GOOSE_ROOT`、`GOOSE_RUNNER`、`STEWARD_MCP_URL`、`FILES_ROOT` 这几项默认值就是对的（goose 装在镜像里；数据都在 `/app/data` 这个数据卷下；goose 和后端在同一个容器里，所以它找我们的工具走 `127.0.0.1:8080`）。
- **老系统的数据不会自动过来。** 这套起来是空库，只有初始的角色和一个管理员。

## 在自己电脑上开发（不用 Docker）

起后端（8290 端口，用本机的 SQLite 文件）：

```bash
cd server && JWT_ALLOW_INSECURE_DEV_KEY=true ~/.local/bin/uv run uvicorn app.main:create_app --factory --port 8290 --reload
```

起界面（5173 端口，`/api` 自动转给 8290）：

```bash
cd web && pnpm install && pnpm dev
```

后端不在 8290 时：`API_TARGET=http://127.0.0.1:别的端口 pnpm dev`。

## 这个文件夹里有什么

| 文件 | 是什么 |
|---|---|
| `docker-compose.yml` | 三个容器加三个可选的工具容器 |
| `.env.example` | 全部设置和说明，复制成 `.env` 再改 |
| `goose-dist/` | 构建时取 goose 的脚本；下不动时把 goose 的包放这里 |
| `tests/` | 上面说的自动检查 |
| `goose-user/` | 以后「每人一个 goose 容器」用的镜像和启动说明，还没用上 |

另外两个镜像的做法在 `../server/Dockerfile` 和 `../web/Dockerfile`。

## 自动检查（不用 Docker，在自己电脑上跑）

核对 `.env.example` 有没有漏掉后端认的设置、`docker-compose.yml` 能不能读、这份手册是不是一个代码块一条命令：

```bash
cd server && ~/.local/bin/uv run pytest ../deploy/tests -q -p no:cacheprovider
```

以后在后端加了新设置而没补到 `.env.example`，这个检查会不过。

## 没验过的（全部）

1. 两个镜像能不能构建出来。尤其是：daocloud 上有没有 `python:3.12-slim-trixie` 这个标签；goose 的 Linux 程序在这个基础镜像里能不能直接跑（构建时会跑一次 `goose --version`，不行会当场报错）。
2. npmmirror 上 goose 的 Linux 程序包：2026-12-31 查的时候它只同步到 1.63.0，1.64.0 的下载地址有回应但没实际下过。下不到会自动换官方 npm 仓库，服务器连不连得上官方仓库不知道。
3. 界面在容器里能不能打包成功（`pnpm build`）。
4. 三个容器的健康检查、启动顺序。
5. nginx 这份设置下，对话的流式返回是不是一个字一个字出来、长回答会不会中途断。
6. 用老系统的工具镜像另起一份，能不能正常用（它们的启动参数是照老系统的部署文件抄的）。
7. 后端容器里起 goose、接公司的模型。`.env.example` 里填好的模型地址（`host.docker.internal:8000`）和模型名是照文档里记的写的，没连过；容器（不在 docker 默认那张网上）连不连得到 172.17.0.1:8000 要看服务器的防火墙，第 7 步有一条命令专门试这个。
8. 数据卷的权限：后端不用 root 跑（编号 10001），第一次建卷时 Docker 应该会把卷的主人设成它，没实际看过。
