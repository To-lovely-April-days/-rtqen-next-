# 每人一个的 goose 容器

**这里的东西都没构建过、没跑过。** 现在后端用的是「本机进程」那种跑法：每个人的 goose 都起在后端容器里面。这个文件夹是给以后的「每人一个容器」（`DockerRunner`）准备的镜像，和打算怎么启动它的说明。`DockerRunner` 本身还没写。

## 为什么要每人一个容器

要让助手在网页版里跑命令、写文件，就得把它关在一个只属于这个人的地方：看不到别人的文件，连不到公司内网里别的机器，占多少 CPU 和内存有上限。本机进程做不到这些。

## 镜像里有什么

- goose 一个程序（从后端镜像 `rtqen-server` 里拿的，同一个版本）
- 一个普通用户 `goose`（编号 10001），不是 root
- 一个工作文件夹 `/work`，goose 自己的数据放在 `/work/.goose`
- 别的都没有：没有 Python、Node、编译器、curl

构建（先要有后端镜像）：

```bash
docker build -t rtqen-goose-user deploy/goose-user
```

## 打算怎么启动（给写 `DockerRunner` 的人看）

先建一张出不去的网（只建一次）：

```bash
docker network create --internal rtqen-goose
```

每个人一个容器，大致是这样（`<...>` 由管家填）：

```bash
docker run -d --name rtqen-goose-<用户编号> --network rtqen-goose --read-only --tmpfs /tmp:size=256m,mode=1777 --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 256 --memory 2g --cpus 1.5 -v rtqen-goose-<用户编号>:/work -e GOOSE_SERVER__SECRET_KEY=<每个容器随机一个> -e GOOSE_PROVIDER=openai -e OPENAI_HOST=http://model-proxy:8000 -e OPENAI_API_KEY=x -e GOOSE_MODEL=<模型名> -e GOOSE_CONTEXT_LIMIT=1000000 -e GOOSE_MODE=approve rtqen-goose-user
```

每一项是干什么的：

| 写法 | 作用 |
|---|---|
| `--network rtqen-goose`（这张网是 `--internal` 的） | 不用宿主机的网（绝不能写 `--network host`）。这张网出不了外网，也到不了公司内网的别的机器，只能连同在这张网上的容器 |
| 不写 `-p` | 不往服务器上开端口。管家也接在这张网上，直接用容器名连它：`ws://rtqen-goose-<用户编号>:3284/acp` |
| `--read-only` 加 `--tmpfs /tmp` | 除了 `/work` 和 `/tmp`，哪里都写不了 |
| `--cap-drop ALL`、`no-new-privileges` | 去掉全部特权，也不能再提权 |
| `--pids-limit`、`--memory`、`--cpus` | 一个人跑的程序再疯，也拖不垮整台服务器 |
| `-v rtqen-goose-<用户编号>:/work` | 这个人自己的卷。别人的卷不挂进来，所以看不到别人的文件 |
| `GOOSE_SERVER__SECRET_KEY` | 连这个 goose 要带的密钥。每个容器随机一个，只有管家知道 |
| `GOOSE_MODE=approve` | 每个工具都先问用户。要不要问由管家按情况定 |

镜像里已经设好：`GOOSE_PATH_ROOT=/work/.goose`、`GOOSE_DISABLE_KEYRING=1`，启动命令是 `goose serve --host 0.0.0.0 --port 3284`（必须听 0.0.0.0，默认只听容器自己的 127.0.0.1，管家连不上）。

## 它只许连两个地方

1. **管家的工具入口**：`http://server:8080/mcp`。做法：把后端容器也接到 `rtqen-goose` 这张网上。
2. **公司的模型**。模型在服务器本机上（172.17.0.1 的 8000–8003），出不去的网上连不到它，所以要有个中间人。两种做法，选一种：
   - 起一个很小的转发容器 `model-proxy`（比如 nginx），同时接 `rtqen-goose` 和默认网，只把请求转给 `host.docker.internal:8000`。上面命令里的 `OPENAI_HOST=http://model-proxy:8000` 就是指它。
   - 让管家自己转发模型请求（`OPENAI_HOST=http://server:8080/...`）。好处是能顺手记每个人用了多少。

除了这两处，它哪里都连不了：这张网上没有别的东西，也没有往外的路。

要注意：同在 `rtqen-goose` 网上的各个 goose 容器互相是连得通的。靠每个容器不同的密钥挡着，连上了也进不去。想连都连不上的话，要么每人单独一张网，要么建网时关掉这张网上容器之间的互通（`docker network create` 时加 `-o com.docker.network.bridge.enable_icc=false`），那样管家和转发容器也得换个接法。哪种合适，等真做的时候在服务器上试。

## 闲置和清理

- 闲置一段时间，管家把容器停掉删掉（`docker rm -f`），卷留着，下次再起还是原来的文件。
- 人离职或要清空时删卷：`docker volume rm rtqen-goose-<用户编号>`。

## 还没验的

- goose 的 Linux 程序在 `debian:trixie-slim` 里能不能直接跑（缺不缺系统库）。镜像构建时会跑一次 `goose --version`，缺了会当场报错。
- `--read-only` 下 goose 还要不要写别的地方（比如 `/home/goose`）。要写的话再加一个 `--tmpfs /home/goose`。
- 后端容器要能启动别的容器，就得能用服务器的 Docker（挂 `/var/run/docker.sock` 或走一个只许做这几件事的小代理）。直接挂 sock 等于把整台服务器交给后端容器，真做之前要单独定这件事。
