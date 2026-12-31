# 每人一个的 goose 容器

**这里的东西都没构建过、没跑过。** 写的这台电脑没有 Docker。管这些容器的代码（`server/app/goose/docker_runner.py` 里的 `DockerRunner`）写完了，但只对着假的 Docker 测过。第一次在服务器上用，请照 `../README.md` 里「每人一个容器」那一节一步步来，把屏幕上的结果贴回来。

## 为什么要每人一个容器

要让助手在网页版里跑命令、写文件，就得把它关在一个只属于这个人的地方：看不到别人的文件，连不到公司内网里别的机器，占多少 CPU 和内存有上限。平时那种跑法（goose 起在后端容器里面）做不到这些，所以那种跑法下「跑命令、写文件」不许开。

## 镜像里有什么

- goose 一个程序（从后端镜像 `rtqen-server` 里拿的，同一个版本）
- 一个普通用户 `goose`（编号 10001），不是 root
- 一个工作文件夹 `/work`：goose 自己的数据在 `/work/.goose`，每条对话的文件在 `/work/sessions/<对话编号>`
- 别的都没有：没有 Python、Node、编译器、curl

## 后端怎么起它

不用手工起。后端（`DockerRunner`）在有人开始对话时给他起一个，相当于这条命令（`<...>` 由后端填）：

```bash
docker run -d --name rtqen-goose-<账号编号> --network rtqen-goose-<账号编号> --read-only --tmpfs /tmp:size=256m,mode=1777 --tmpfs /home/goose:size=64m,mode=0700,uid=10001,gid=10001 --cap-drop ALL --security-opt no-new-privileges:true --init --pids-limit 256 --memory 2g --memory-swap 2g --cpus 1.5 -v rtqen-goose-<账号编号>:/work -e GOOSE_SERVER__SECRET_KEY=<每个容器随机一个> -e GOOSE_PROVIDER=openai -e OPENAI_HOST=http://server:8080 -e OPENAI_BASE_PATH=internal/model/v1/chat/completions -e OPENAI_API_KEY=<这个容器专用的随机令牌> -e GOOSE_MODEL=<模型名> rtqen-goose-user
```

每一项是干什么的：

| 写法 | 作用 |
|---|---|
| `--network rtqen-goose-<账号编号>`（这张网是 `internal` 的） | 不用宿主机的网。这张网是这个人一个人的：后端起容器前建好，把自己也接上去，容器关掉时删。它出不了外网，也到不了公司内网的别的机器，只能连同在这张网上的容器，而上面只有后端和这个人的容器 |
| 不写 `-p` | 不往服务器上开端口。后端也接在这张网上，按容器在这张网上的地址连它：`ws://<容器地址>:3284/acp` |
| `--read-only` 加两个 `--tmpfs` | 除了 `/work`、`/tmp`、`/home/goose`，哪里都写不了 |
| `--cap-drop ALL`、`no-new-privileges` | 去掉全部特权，也不能再提权 |
| `--pids-limit`、`--memory`、`--memory-swap`、`--cpus` | 一个人跑的程序再疯，也拖不垮整台服务器。数值在 `.env` 里（`GOOSE_DOCKER_MEMORY` 这几项） |
| `-v rtqen-goose-<账号编号>:/work` | 这个人自己的卷。别人的卷不挂进来，所以看不到别人的文件。也不挂服务器上的任何目录 |
| `GOOSE_SERVER__SECRET_KEY` | 连这个 goose 要带的密钥。每个容器随机一个，只有后端知道 |
| `OPENAI_HOST`、`OPENAI_BASE_PATH`、`OPENAI_API_KEY` | 模型经后端转，见下一节 |

## 它只连得到一个地方：后端

每个人的那张网上只有两样：他的 goose 容器，和后端（名字叫 `server`）。goose 要用的两样东西都在后端上：

1. **我们的工具**：`http://server:8080/mcp`（每次调用带着这个人的身份令牌）。
2. **公司的模型**：`http://server:8080/internal/model/v1/chat/completions`。后端认出是谁的容器（按那个容器专用的随机令牌），换上真的模型密钥再转给模型，回答一点点流回去。

为什么模型要经后端转，而不是让容器直接连：

- 容器直接连模型，这张网就得出得去，至少得够得着服务器本机。那样用户在容器里跑的代码也够得着服务器本机上别的端口（老系统、RAGFlow、数据库）。经后端转，这张网可以完全出不去。
- 真的模型地址和密钥不进容器。打开「跑命令」以后，用户的代码读得到容器里所有的环境变量；容器里只有一个容器专用的令牌，容器一停就作废。
- 每个模型请求都知道是谁的容器发的。

拦不住的一点（Docker 做不到）：用户的代码可以拿容器里的那个令牌，自己经后端去问模型。goose 本来就要这样问，分不开。能做到的是：他只能问模型，够不着模型那台机器上别的东西，也拿不到真密钥。

后端的端口在这些网上是整个露着的。所以后端自己再挡一道：从这些网来的请求（来源地址落在 `GOOSE_DOCKER_POOL` 那一大段里的）只放行 `/mcp` 和 `/internal/model`，别的（登录、各种接口）一律拒绝。这一道要后端看得到来访的真地址才挡得严，`docker-compose.docker-runner.yml` 里已经把 `--forwarded-allow-ips` 从「谁都信」改成了只信界面那张网。

## 各人的容器互相连不到

Docker 的规矩是：同一张网上的容器默认互相连得通，不同的网之间是隔开的。所以不能让大家共用一张网：那样一个人在容器里跑的代码能扫到别人的 goose（靠密钥挡着），还能连上别人的代码自己开的端口（比如他起的一个网页服务），那个没有东西挡。

现在是每人一张网：

- 网叫 `rtqen-goose-<账号编号>`，网段从 `GOOSE_DOCKER_POOL`（默认 `10.213.0.0/16`）里切一小块（`/28`），和服务器上已有的网段撞了会自动换下一块。
- 后端起容器前建网，并把自己接上去；容器关掉（闲置到点、后端退出）时把自己摘下来、把网删掉。
- 后端重启后把还跑着的容器认回来时，会把自己重新接到它们的网上，并删掉没有容器在用的网。
- 同时在用的人数上限是切得出多少块：默认 4096。

看现在有哪些网：

```bash
docker network ls --filter label=rtqen.goose=1
```

退回去的办法：`.env` 里设 `GOOSE_DOCKER_ISOLATION=shared`，所有人的容器接同一张网 `rtqen-goose`（后端建、后端自己接上去）。那样各人的容器互相连得通，只在每人一张网在服务器上跑不通时临时用，用的时候不要开「跑命令」。

确实要让容器直接连模型（转发有问题时临时排查），在 `.env` 里设 `GOOSE_DOCKER_MODEL=direct`：各人的网会建成出得去的。不推荐。

## 闲置和清理

- 一个人 `GOOSE_IDLE_MINUTES` 分钟没用，后端把他的容器停掉删掉，卷留着，下次再起还是原来的文件。
- 后端正常退出时把容器都停掉。后端是崩掉、被杀掉的，容器还跑着；后端再起来时会按标签（`rtqen.goose=1`）把它们认回来，密钥从容器的环境变量里读回，之后照常算闲置。
- 看现在起着哪些：

```bash
docker ps --filter label=rtqen.goose=1
```

- 人离职或要清空他的文件时删卷（先确认他的容器已经停了）：

```bash
docker volume rm rtqen-goose-<账号编号>
```

## 还没验的

- goose 的 Linux 程序在 `debian:trixie-slim` 里能不能直接跑（缺不缺系统库）。镜像构建时会跑一次 `goose --version`，缺了会当场报错。
- `OPENAI_BASE_PATH` 这个设置 goose 1.64.0 认不认（照它的源码是认的，没实际试过）。不认的话模型请求会打到后端的 `/v1/chat/completions`，对话会报连不上模型。
- `--read-only` 下 goose 还要不要写别的地方。现在给了 `/tmp` 和 `/home/goose` 两块临时盘。
- 新建对话时后端让容器自己建工作文件夹（`docker exec ... mkdir -p /work/sessions/<对话编号>`），所以后端要有「在容器里执行命令」这项 Docker 权限。
- 每人一张网这一整套（建网、切网段、把后端接上去和摘下来、删网）只对着假的 Docker 测过。尤其没验过：后端按主机名找不找得到自己的容器；后端同时接着几十上百张网时 Docker 和服务器吃不吃得消。
- 后端容器（不是 root）靠 `DOCKER_GID` 读 `/var/run/docker.sock`，组编号对不上会报连不上 Docker。
- 直接挂 sock 等于把整台服务器交给后端容器。想收紧，可以在中间加一个只放行「容器、网络、卷」这几类操作的 Docker 转发（比如 docker-socket-proxy），再把 `GOOSE_DOCKER_HOST` 指过去；这个没做。
