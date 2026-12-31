# 部署新系统（rtqen-next）

**这里的文件和命令一样都没在服务器上跑过。** 写的这台电脑上没有 Docker，只做了三件事：检查了两个 compose 文件的格式、核对了 `.env.example` 没漏设置（有一个自动检查，见最后一节）、把「从清华源装 Python 依赖」那一步在本机试通了。镜像没构建过，容器没起过。所以每一步跑完请把屏幕上的结果贴回来，有问题当场改。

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

生成数据库口令、登录密钥，和联网搜索、流程模拟两个容器的口令，直接填进去：

```bash
sed -i "s/^POSTGRES_PASSWORD=$/POSTGRES_PASSWORD=$(openssl rand -hex 24)/; s/^JWT_SIGNING_KEY=$/JWT_SIGNING_KEY=$(openssl rand -hex 32)/; s/^SEARXNG_SECRET=$/SEARXNG_SECRET=$(openssl rand -hex 16)/; s/^DWSIM_TOKEN=$/DWSIM_TOKEN=$(openssl rand -hex 16)/" .env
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

也可以不改 `.env`，在界面的「系统设置」里换「对话模型」：那里填过的盖过 `.env` 里的，存了以后每个人下一次提问就用新的（正在答的那一问照旧答完）。注意地址是后端容器去连的，服务器本机上的模型要写 `http://host.docker.internal:8000/v1`，不能写 `127.0.0.1`。那里的「内置演示」在新系统里没有，选了它就还是用 `.env` 里的。

公司的模型要是收图片，在「系统设置」里把「解析时看图」（`vision.enabled`）设成 `true`，助手才有「看图」「识别文字」「看画面」这几个工具；它默认是关的。模型不收图片就不要开。

### 8. 接 RAGFlow（RAGFlow 装好之后）

不接也能启动，只是资料库是假的（存在内存里，重启就清空）。接法：编辑 `.env`，去掉 `RAGFLOW_URL` 和 `RAGFLOW_API_KEY` 两行行首的 `#`，填上密钥。

```bash
nano .env
```

改完让后端重新读设置：

```bash
docker compose up -d server
```

### 9. 工具容器（跑代码、导出 PDF、内置浏览器、联网搜索；可选）

四个容器：`sandbox`（跑代码、做文件）、`office`（转 PDF、检查做好的文件）、`browser`（内置浏览器）、`searxng`（联网搜索）。前三个从 `deploy/sandbox`、`deploy/office`、`deploy/browser` 里的文件构建（这几个文件夹是从老系统原样搬来的），镜像名是 `rtqen-sandbox` 这样带 `rtqen` 前缀的，和老系统正在跑的那几个互不相干。会多占几个 G 内存。

构建（要十几分钟，浏览器那个最大）：

```bash
nohup docker compose --profile tools build > build-tools.log 2>&1 &
```

`.env` 里的 `SEARXNG_SECRET` 要有值（第 4 步那条命令会生成；没有默认值，空着时 `searxng` 不肯起，会报 `searxng-check` 没成）。`.env` 是以前建的、里面没有这两项或还是老的默认值，就先补上：

```bash
sed -i -E '/^(# ?)?(SEARXNG_SECRET|DWSIM_TOKEN)=/d' .env && printf '\nSEARXNG_SECRET=%s\nDWSIM_TOKEN=%s\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 16)" >> .env
```

启动（上面补过口令的，这一条也会让后端重新读）：

```bash
docker compose --profile tools up -d
```

后端在容器里用这些地址找它们，都是系统设置里的默认值，不用另外配：`http://sandbox:8000`、`http://office:3000`、`http://browser:8100`、`http://searxng:8080`。起来以后在界面的「系统设置 › 助手工具」里看每一项是不是「正常」。

另外两个各有自己的开关：

**Docker 版本。** 跑代码的那张网（和「每人一个容器」时各人的网）要连服务器自己这一头的地址也去掉，不然员工写的代码够得着服务器上听在 0.0.0.0 的东西（SSH、模型……）。这一项（`gateway_mode_ipv4=isolated`）要 Docker 28 以上，先看版本：

```bash
docker version --format '{{.Server.Version}}'
```

低于 28 的，最好升级 Docker。暂时升不了，就在 `.env` 里设 `SANDBOX_GATEWAY_MODE=nat`（用了「每人一个容器」的再设 `GOOSE_DOCKER_GATEWAY=nat`），**并且**用防火墙挡住这两段网来找服务器自己的请求（重启服务器后要再加一遍，或者写进开机脚本）：

```bash
sudo iptables -I INPUT -s 172.31.92.0/24 -j DROP
```

```bash
sudo iptables -I INPUT -s 10.213.0.0/16 -j DROP
```

这次更新给几张网定了网段、多了两张网，已经起过旧的那一版的，要先停掉再起（数据卷不受影响）：

```bash
docker compose --profile tools --profile dwsim down
```

**沙箱隔开没有。** 起来以后试三下。第一下：每次运行的用户编号要不一样（两万以上），而且看不到别人的文件（后面是空的 `[]`）。多跑两遍，编号会变：

```bash
docker compose exec -T server python -c "import httpx;print(httpx.post('http://sandbox:8000/run',json={'code':'import os,glob;print(os.getuid(),glob.glob(\"/tmp/run-*/in/*\"))'},timeout=60).json())"
```

第二下：连服务器自己这一头，要看到 `连不上`，看到 `通了` 就是上面 Docker 版本那一条没弄好：

```bash
docker compose exec -T server python -c "import httpx;print(httpx.post('http://sandbox:8000/run',json={'code':'import socket\ntry:\n  socket.create_connection((\"172.31.92.1\",22),3);print(\"通了\")\nexcept OSError as e:\n  print(\"连不上\",e)'},timeout=60).json())"
```

第三下：从沙箱里找后端，要看到 `403`：

```bash
docker compose exec -T server python -c "import httpx;print(httpx.post('http://sandbox:8000/run',json={'code':'import http.client\nc=http.client.HTTPConnection(\"server\",8080,timeout=5);c.request(\"GET\",\"/healthz\");print(c.getresponse().status)'},timeout=60).json())"
```

内置浏览器也试一下：在对话里让助手「用内置浏览器打开 http://server:8080」，应该说不让打开。

- 流程模拟（DWSIM）：`docker compose --profile dwsim up -d`。镜像要从 ghcr.io 拉，服务器拉不动的话先在别处拉好再导进来。口令在 `.env` 的 `DWSIM_TOKEN`，没有默认值，空着时它不肯起（会报 `dwsim-check` 没成）。
- 画图（要显卡）：老系统里它不是容器，是直接起在显卡那台机器上的。接着用那一个就行：在「系统设置」里把图像服务的地址填成 `http://host.docker.internal:8003`。`docker-compose.yml` 里也留了一个 `imagegen` 容器的位置（`--profile imagegen`），但 `deploy/imagegen` 里现在只有程序、没有 Dockerfile，用不了。

**PPT 模板。** 助手做 PPT 用的 30 套模板（`.pptx`）和封面图（`previews/`）因为许可不许转发，没有放进 git，`git clone` 和 `git pull` 都不会带过来，要从开发的那台电脑手工拷到服务器的 `deploy/ppt-templates`（一共约 100 MB）。在开发电脑的仓库根目录执行，「用户@服务器」换成你登录服务器用的：

```bash
scp -r deploy/ppt-templates/*.pptx deploy/ppt-templates/previews 用户@服务器:/srv/rtqen-next/deploy/ppt-templates/
```

这个文件夹只读地挂进后端容器（`/app/ppt-templates`）。拷完到后台的「PPT 模板」里点一次「导入自带模板」。没拷的话做 PPT 只有「自由设计」和三套自带主题。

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

新版本的表多了列的话，后端启动时自己补上，不用手工改数据库；补了什么写在后端日志里（「数据库里缺的列已经补上」）。换之前先备份一次。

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

进数据库看：

```bash
docker compose exec pg psql -U rtqen rtqen
```

彻底删掉，**连数据一起删，找不回来**（只在确定不要这套数据时用）：

```bash
docker compose --profile tools down -v
```

## 备份和恢复

后端自己会备份（只在用 PostgreSQL 时；本机用 SQLite 试的时候不备份）。在界面的「系统设置 › 备份与远程接入」里看最近一次的结果，也可以点「立即执行」。失败了管理首页会一直挂着告警，直到同一种备份成功一次。

| 哪种 | 备什么 | 多久一次（系统设置里可改） |
|---|---|---|
| 本地增量 | 数据库（`pg_dump`） | 6 小时 |
| 本地全量 | 数据库 + 上传的原件 | 7 天 |
| 异地全量 | 全量再抄一份到另一个目录 | 3 天；系统设置里填了 `backup.remote_dir` 才做 |

备份文件在后端的数据卷里（`/app/data/backup`）：`db-日期-时间.dump`、`full-日期-时间.dump`、`files-日期-时间.tar.gz`。旧的自动清理：数据库快照留最近 28 份，全量留最近 4 份（`backup.keep_incremental`、`backup.keep_full`）。

知识库（RAGFlow）里的东西不备份。恢复以后原件还在，到「系统设置 › 参数」最下面那一行点「重建」，后端会把对不上的文件重新送进知识库。

要注意：备份和数据在同一个数据卷、同一块盘上，盘坏了一起没。异地目录要挂一块别的盘进后端容器，再在系统设置里把 `backup.remote_dir` 填成容器里的那个路径。

看有哪些备份：

```bash
docker compose exec server ls -lh /app/data/backup
```

把一份备份拿到服务器上（把名字换成上一步看到的）：

```bash
docker compose cp server:/app/data/backup/full-20270101-020000.dump /srv/rtqen-next/
```

恢复数据库。**会把现在库里的数据换成备份里的**，先停后端：

```bash
docker compose stop server web
```

```bash
docker compose exec -T pg pg_restore -U rtqen -d rtqen --clean --if-exists --no-owner < /srv/rtqen-next/full-20270101-020000.dump
```

恢复原件（把同一时刻的 `files-….tar.gz` 解回原件目录；先拿到服务器上，再放回容器里解开）：

```bash
docker compose run --rm --no-deps -v /srv/rtqen-next:/restore:ro server sh -c "mkdir -p /app/data/files && tar -xzf /restore/files-20270101-020000.tar.gz -C /app/data/files"
```

再起来：

```bash
docker compose up -d
```

不靠后端、手工导一份数据库：

```bash
docker compose exec -T pg pg_dump -U rtqen -Fc rtqen > /srv/rtqen-next/rtqen-$(date +%F).dump
```

## 搬老系统的数据

脚本在 `migrate/migrate_old.py`，说明写在它开头。在真的 PostgreSQL 16 上跑通过（老库是按老系统的建表语句现造的，里面只有几行样例数据），**没有对着公司真的老库跑过**。它搬账号、角色、公司、部门、职位、终端绑定、注册申请、系统设置、操作记录、资料库、文件夹、文件记录和它们的信息、分享、客户端钥匙，以及磁盘上的原件；编号、口令、状态的写法原样保留。分块和向量不搬：文件会被标成「等待」，后端起来后自己一份份送进 RAGFlow。

要点：

- 新库要是空的。最省事的顺序是：先只起数据库（`docker compose up -d pg`），搬完数据，再起后端。后端第一次启动时发现管理员、角色已经在了，就不会再建。
- 老系统的「系统设置」会一起搬过来，里面的对话模型（地址、模型名、密钥）在新系统里也管用，盖过 `.env` 里的。搬完到「系统设置」里核对一下地址后端容器连不连得到。
- 默认只试跑，什么都不写，打一份报告。看过没问题，同一条命令后面加 `--apply`。
- 老库和新库都要从跑脚本的地方连得到。新库默认不对外开端口，最简单是在后端容器里跑（它连得到 `pg`），老库的地址写服务器的地址。

试跑（把老库的地址、口令和老系统存原件的目录换成实际的；老原件目录要先挂进容器，这里挂在 `/old-files`）：

```bash
docker compose run --rm --no-deps -v /srv/rtqen-next/deploy/migrate:/migrate:ro -v /老系统的原件目录:/old-files:ro server python /migrate/migrate_old.py --source postgresql://老库用户:口令@host.docker.internal:5432/htagent --files-from /old-files --files-to /app/data/files
```

脚本要用后端的表定义，所以放在后端的镜像里跑；新库的地址它直接用容器里已经有的那个（`DATABASE_URL`），不用写。

也可以不用容器，在装了 uv 的电脑上直接跑（在仓库的 `server` 文件夹里，新库的地址要自己写）：

```bash
~/.local/bin/uv run python ../deploy/migrate/migrate_old.py --source postgresql://老库用户:口令@老库地址:5432/htagent --target postgresql://rtqen:口令@新库地址:5432/rtqen --files-from /老系统的原件目录 --files-to /新系统的原件目录
```

老系统是公司、总部各一个库：各跑一次，第二次加 `--merge`。

搬完以后，新系统的 `JWT_SIGNING_KEY` 最好填成老系统用的那一个：已经发出去的桌面客户端在公司里直连内网时对的暗号是用它算的，换了的话客户端只能一直走中转（照样能用，只是慢）。

## 每人一个容器跑 goose（要让助手跑命令、写文件时才需要）

平时每个人的 goose 起在后端容器里面，所以不许开「跑命令、写文件」。要开，就得换成每人一个容器：每个人的 goose 关在自己的容器里，只有自己的一个数据卷，接在他自己的一张出不去的网上，只连得到后端，连不到别人的容器。细节和为什么这样做见 `goose-user/README.md`。**这一套一次都没在 Docker 上跑过。**

代价要先知道：后端要能用服务器的 Docker（把 `/var/run/docker.sock` 挂给它）。能用 Docker 就等于能管整台服务器，所以后端一旦被攻破，服务器也就被攻破了。

查服务器上 docker 这个组的编号，填到 `.env` 的 `DOCKER_GID`：

```bash
stat -c %g /var/run/docker.sock
```

（先看上面第 9 步「Docker 版本」：各人的网同样要 Docker 28 以上，低于 28 时后端会直接报出来，不会悄悄起。）

看两个网段有没有和服务器上现有的撞（默认界面那张网用 172.31.90.0/24，各人的 goose 网从 10.213.0.0/16 里切；有输出就是撞了，在 `.env` 里换 `RTQEN_FRONT_SUBNET`、`GOOSE_DOCKER_POOL`）：

```bash
ip -4 route | grep -E '172\.31\.90\.|10\.213\.'
```

构建每人一个容器用的镜像（要先有后端镜像）：

```bash
docker compose -f docker-compose.yml -f docker-compose.docker-runner.yml --profile goose-image build goose-user
```

停掉现在的（数据卷不受影响）：

```bash
docker compose down
```

带着叠加文件起来。**以后所有的 `docker compose` 命令都要带这两个 `-f`**，不然后端会变回平时那种跑法：

```bash
docker compose -f docker-compose.yml -f docker-compose.docker-runner.yml up -d
```

发一句话试试，然后看是不是给这个人起了一个容器：

```bash
docker ps --filter label=rtqen.goose=1
```

再看是不是每人一张网（名字是 `rtqen-goose-` 加账号编号；人走了、容器关了，网也跟着没了）：

```bash
docker network ls --filter label=rtqen.goose=1
```

对话报「找不到后端自己的容器」时，在 `.env` 里把 `GOOSE_DOCKER_BACKEND` 填成后端容器的名字（一般是 `rtqen-server-1`），再起一遍。

对话报「连不上 Docker」「没有镜像」「STEWARD_MCP_URL」之类的话时，把那句话和下面的输出贴给我：

```bash
docker compose -f docker-compose.yml -f docker-compose.docker-runner.yml logs --tail 80 server
```

这些都通了以后，才可以在 `.env` 里打开 `GOOSE_DEVELOPER_TOOLS`（如 `shell,write`）。没换成每人一个容器就开了它，后端不肯启动，日志里会写明原因。

## 桌面客户端（在外面用）

后端这边的接口已经有了（登录换钥匙、通道把关、在公司里直连内网时对暗号、后台管钥匙），和老系统发出去的客户端用的是同一套地址和字段。云服务器上的中转（WireGuard）和公司服务器上收紧端口的脚本在 `wg-relay/`（从老系统原样搬来，用法见 `wg-relay/README.md`），客户端的源码在仓库的 `client/`。

**客户端连的是哪个地址，是写死在客户端程序里的：公司服务器在通道里的地址加 8080 端口（`10.8.0.3:8080`）。** 登录换钥匙和之后的每一个请求都发到那里。云服务器上的中转只管把通道接通，不会改端口，也改不了。所以：

- **新系统的界面开在 8280 的时候，已经发出去的客户端连不到新系统。** 老系统还在 8080 上跑着，它们连的就还是老系统；老系统一停，它们就连不上了。
- 要让它们连到新系统，新系统的界面（nginx 那个容器）必须在公司服务器的 **8080** 上应答。
- 不能用防火墙把 8080 转到 8280 来凑（`iptables` 的 `REDIRECT`）：那样请求会经过 Docker 的转发程序，nginx 看到的来源地址就变成了 Docker 自己的，而后端正是靠来源地址认是哪把钥匙来的（nginx 写在 `X-Forwarded-For` 里，后端只信界面那张网上传来的），结果是门铃钥匙、收回的钥匙都拦不住。也不能把 8080 直接指到后端：那个头可以随便编。

切换的做法（老系统停用的那一天做）：

先停老系统里占着 8080 的那个界面容器（在老系统的部署文件夹里做，命令按老系统的手册）。确认 8080 空出来了，下面这条没有输出才对：

```bash
ss -ltn | grep -E ':8080\s'
```

在 `.env` 里把 `WEB_PORT` 改成 `8080`，然后重新起界面：

```bash
docker compose up -d web
```

这以后同事在浏览器里打开的地址也变成 `http://服务器地址:8080`，和老系统原来的一样，收藏夹不用改。「系统设置」里填的内网直连地址（客户端在公司里直连用的）也要是这个 8080 的地址。

老系统的 `wg-lockdown.sh`（收紧从通道进来的人能碰到的端口）默认放行的就是 8080，不用改。

**两套并行的时候想先试新系统**：不动已经发出去的客户端，找一台测试电脑，给客户端设一个环境变量 `RTQEN_TARGET=10.8.0.3:8280` 再打开它（客户端认这个变量，登录和之后的请求都会改发到 8280）。公司服务器上要先放行 8280（在 `deploy/wg-relay` 文件夹里，用 root）：

```bash
./wg-lockdown.sh on 8080 8280
```

试完改回去：

```bash
./wg-lockdown.sh on 8080
```

还要一条才算真的接上：新系统的 `JWT_SIGNING_KEY` 和钥匙记录。钥匙是老系统发的，记在老库里；搬数据的脚本会把它们搬过来（见上一节）。没搬的话新系统不认识这些钥匙的通道地址，会当成公司内网来的请求放行，把关就不起作用了。

## 助手在同事自己电脑上干活（要用客户端；可选）

同事第一次在客户端里打开这一项时，客户端从公司服务器下载助手的程序（goose）。所以要先把程序包放到服务器上，三种电脑的一共约 180 MB。在公司服务器的 `deploy` 文件夹里跑：

```bash
python3 goose-client/fetch_goose_client.py
```

只要 Windows 的（约 58 MB）：

```bash
python3 goose-client/fetch_goose_client.py win32-x64
```

看放好了没有（应该有 `goose-win32-x64-1.64.0.tgz`）：

```bash
ls -lh goose-client
```

每一种都会打印「放好了」和一个 SHA-256。这个数要和客户端源码 `client/internal/localgoose/pins.go` 里写的一样，不一样的话同事那边会报「下载的程序核对不上」。服务器上不了网的话，它会说要下哪个文件、改成什么名字放进来，放好再跑一遍（会核对）。

不用重启，放进去就能下。没放的时候，同事会看到「公司服务器上还没有放本机助手的程序，请联系管理员」。

**同事在 Windows 上怎么试**（没在真的 Windows 上跑过，先找一台测试电脑）：

1. 用新打的 `RTQEN.exe`（`client/README.md` 的「打包」；老的没有这一项）。它连的是 `10.8.0.3:8080`；新系统还开在 8280 时，照上一节「两套并行的时候想先试新系统」设 `RTQEN_TARGET`。
2. 登录，点输入框左边的「＋」，选「在这台电脑上跑」，看完说明点「打开」。
3. 点「下载」。在外面经中转约 3 分钟，下完自己核对、自己连上。
4. 选一个工作文件夹，最好新建一个空的来试。整个盘和个人文件夹本身不能选。
5. 说一句「在这个文件夹里建一个 试试.txt，写上今天的日期」。会出一张卡，写着要做什么；点「允许这一次」才做，点「这次不允许」就不做。

杀毒软件拦了的话，把它弹的那个窗口截图，再把 `%AppData%\RTQEN\rtqen.log` 一起贴给我。

## 客户门户（给客户用的查资料、报修、查进度；可选）

单独的一个容器 `rtqen-portal-1`，端口 **8380**（被占了就在 `.env` 里改 `PORTAL_PORT`，下面命令里的 8380 跟着换），默认不启动。源码在仓库的 `portal/`。没在服务器上构建过、起过。

查 8380 有没有被占（什么都不输出就是空着）：

```bash
ss -ltn | grep -E ':8380\s'
```

构建：

```bash
docker compose --profile portal build portal
```

启动：

```bash
docker compose --profile portal up -d portal
```

试一下转不转得到后端（应该输出 `[]` 或一段资料）：

```bash
curl -s -X POST -H 'Content-Type: application/json' -d '{"query":"加热不升温"}' http://127.0.0.1:8380/api/portal/search
```

再试一下别的接口有没有挡住（应该输出 `404`）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8380/api/users
```

停掉：

```bash
docker compose --profile portal stop portal
```

要知道的：

- 上面「全部停掉」的命令不带 `--profile portal` 时停不掉它。门户开着的话，先停它再停别的。
- 查得到的只有「公开库」里、密级是公开、确认发布了的资料。一份都没发布时，查什么都是空的。
- 这几页不用登录，谁都能发请求，所以 nginx 按来访地址限了速（每秒 5 个）。要放到公网上，前面得再加一层 https 的网关，那时限速要改成按网关传来的真实地址（`portal/nginx.conf.template` 开头写了）。
- 通道里收紧过端口（`wg-lockdown.sh`）的，从通道进不来 8380，不用另外管。

## 几件要知道的事

- **后端只起一个进程。** 每个人的 goose 是后端自己管着的，起多个进程会各管各的。
- **goose 平时跑在后端容器里面**，和后端同一个用户。所以网页版只给它开我们自己的工具和技能，不开跑命令、写文件；要开那两样，先换成每人一个容器（上面那一节）。
- **技能装在后端镜像里。** 构建时把仓库根的 `skills/` 放进了 `/app/skills`，所以服务器上要有整个仓库，不能只拷 `deploy` 文件夹；改了技能文件，要重新构建 `server` 再起。
- **界面和后端那张网的网段是固定的**（`172.31.90.0/24`）：后端只信这张网上传来的来访地址，跑代码的容器冒充不了别人。和服务器上别的网段撞了，在 `.env` 里换 `RTQEN_FRONT_SUBNET`。
- **跑代码的容器、内置浏览器各自一张网，其余工具（转 PDF、联网搜索、流程模拟、画图）共用一张**（`172.31.92.0/24`、`172.31.93.0/24`、`172.31.94.0/24`，`.env` 里的 `RTQEN_SANDBOX_SUBNET`、`RTQEN_BROWSER_SUBNET`、`RTQEN_TOOLS_SUBNET`）：后端连得到它们，它们来找后端的一律拒绝；数据库不在这三张网上。
- **退出登录、被顶下线、口令被重置以后，助手手里的工具也马上不能用了**：正在答的那一问，字还会写完，再调工具会被拒绝。
- **登录输错口令有次数限制**：同一个账号 10 分钟错 5 次锁 10 分钟；同一个来访地址 10 分钟错 30 次停 10 分钟。记在后端内存里，重启后端就清零。
- **界面这一层的设置**（`web/nginx.conf.template`）：上传最大 512 MB；对话是一点点流回来的，所以关了缓冲、读超时放到一小时；把来访的地址传给后端，操作记录里的 IP 才是同事电脑的，不是 nginx 的。
- **8290 默认只绑在 127.0.0.1。** 要让别的机器直接连后端，在 `.env` 里设 `API_BIND=0.0.0.0`。那样的话操作记录里的 IP 可以被直接连 8290 的人伪造，没必要就不要开。
- **模型在哪配**：`.env` 里「公司的模型」那一段，核对办法在第 4 步、试通的办法在第 7 步。从容器里连服务器本机上的模型，地址要写 `http://host.docker.internal:8000`，不能写 `127.0.0.1`。
- **`.env` 里哪些不用管**：`GOOSE_BIN`、`GOOSE_ROOT`、`GOOSE_RUNNER`、`STEWARD_MCP_URL`、`FILES_ROOT`、`SKILLS_DIR` 这几项不用填（goose 装在镜像里；数据都在 `/app/data` 这个数据卷下；goose 找我们的工具的地址 compose 已经设成容器里的 `127.0.0.1:8080`）。
- **老系统的数据不会自动过来。** 这套起来是空库，只有初始的角色和一个管理员。要搬见「搬老系统的数据」。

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
| `docker-compose.yml` | 平时的三个容器，加可选的工具容器 |
| `docker-compose.docker-runner.yml` | 「每人一个容器」时叠在上面用的 |
| `.env.example` | 全部设置和说明，复制成 `.env` 再改 |
| `goose-dist/` | 构建时取 goose 的脚本；下不动时把 goose 的包放这里 |
| `goose-client/` | 取「给同事电脑下载的 goose」的脚本，取来的包也放这里 |
| `goose-user/` | 每人一个 goose 容器用的镜像，和它怎么被起的说明 |
| `sandbox/` `office/` `browser/` `imagegen/` | 工具容器的程序（从老系统原样搬来） |
| `searxng/` | 联网搜索的设置文件 |
| `ppt-templates/` | 做 PPT 的模板（`.pptx` 和封面图不在 git 里，要手工拷，见第 9 步） |
| `migrate/` | 搬老系统数据的脚本 |
| `wg-relay/` | 云服务器上的中转、公司服务器上收紧端口的脚本（从老系统原样搬来） |
| `tests/` | 下面说的自动检查 |

另外几个镜像的做法在 `../server/Dockerfile`、`../web/Dockerfile` 和 `../portal/Dockerfile`。

## 自动检查（不用 Docker，在自己电脑上跑）

核对 `.env.example` 有没有漏掉后端认的设置、两个 compose 文件能不能读、这份手册是不是一个代码块一条命令，再用两个假库把搬老数据的脚本跑一遍：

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
6. 工具容器（sandbox、office、browser、searxng、dwsim）在这里构建、启动能不能正常用（构建文件和启动参数是照老系统的部署文件来的）。
7. 后端容器里起 goose、接公司的模型。`.env.example` 里填好的模型地址（`host.docker.internal:8000`）和模型名是照文档里记的写的，没连过；容器（不在 docker 默认那张网上）连不连得到 172.17.0.1:8000 要看服务器的防火墙，第 7 步有一条命令专门试这个。
8. 数据卷的权限：后端不用 root 跑（编号 10001），第一次建卷时 Docker 应该会把卷的主人设成它，没实际看过。
9. 「每人一个容器」整套：镜像、每人一张出不去的网（后端建网、把自己接上去、用完删掉）、后端用服务器的 Docker、模型经后端转、从容器来的请求只放行两处。全部只对着假的 Docker 测过。
9a. 桌面客户端连新系统：客户端认死 `10.8.0.3:8080` 是读它的源码得出的；`WEB_PORT=8080` 以后从通道进来的请求，nginx 看到的来源地址是不是钥匙在通道里的地址（Docker 直接转发时应该是），没有在服务器上验过。验法：用客户端登录一次，在「操作记录」里看那次登录的 IP 是不是 `10.8.0.x`。
9b. 助手在同事自己电脑上干活：取程序包的脚本没有真的下载过；WebSocket 经真的 nginx 和真的通道、`UVICORN_WS_PING_TIMEOUT`、从通道里下载程序包，都没试过。验法：用客户端打开这一项，能显示就绪，让助手跑一条命令，点了「允许」才跑。
10. 备份：真的 `pg_dump` 没跑过（测试里是假的）；上面「备份和恢复」里的恢复命令没跑过。
11. 搬老数据的脚本：在真的 PostgreSQL 上用现造的老库（几行样例数据）跑通过，没有对着公司真的老库跑过；在后端容器里跑的那条命令也没跑过。
12. 仓库根的 `skills/` 作为另一个构建文件夹装进后端镜像（`COPY --from=skills`）：没实际构建过。
13. 后端按 `FORWARDED_ALLOW_IPS`（界面那张网的网段）认 nginx 传来的来访地址：登录一次，看「操作记录」里的 IP 是不是同事电脑的。
14. 客户门户的镜像没构建过；`portal/nginx.conf.template` 里的接口白名单、限速没在真的 nginx 上跑过（门户的页面和接口在本机对着后端走通了）。
15. 沙箱「每次运行换一个用户」、内置浏览器的出门检查（`browser/egress.py`）、网关地址去掉（`isolated`）、后端拒绝工具容器来的请求：程序在本机测过，出门检查用真的 Chromium 试过（跳转和 WebSocket 都进不了内网，但用的是 Node 版 Playwright，不是镜像里 Python 的 1.48），容器里的没试过。验法在第 9 步。
15a. 工具容器共用的那张网（`172.31.94.0/24`）、没填口令时 `searxng-check`、`dwsim-check` 拦下来、PPT 模板挂进后端：只核对过部署文件，没真的起过。验法：不填 `DWSIM_TOKEN` 起流程模拟应该报 `dwsim-check` 没成；助手能搜网页、能导出 PDF。
16. `wg-relay/` 的两个脚本在老系统里用过，搬过来以后没有再跑。
