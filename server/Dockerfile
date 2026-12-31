# 管家后端（Python）的镜像。没在服务器上构建过，第一次构建请把屏幕上的结果贴回来。
#
# 构建要另外带上两个文件夹：deploy/goose-dist（取 goose 的脚本在里面）、仓库根的 skills（系统自带的技能和规矩）。
# 用 deploy/docker-compose.yml 构建时已经带好；单独构建这样写（在仓库根目录）：
#   docker build --build-context goose-dist=deploy/goose-dist --build-context skills=skills -t rtqen-server server
#
# 镜像和软件包都走国内的源：基础镜像 docker.m.daocloud.io，Python 包清华源，goose 走 npmmirror（不行再走官方）。

# 钉死 trixie（Debian 13）：它自带的 pg_dump 是 17 版，能备份 16 版的库；老一代（bookworm）自带的是 15 版，备份不了
ARG PY_IMAGE=docker.m.daocloud.io/library/python:3.12-slim-trixie

# ── 第一段：取 goose ──
# goose 是一个单独的可执行文件。它在 npm 上分成两个包：@aaif/goose-acp 只是个找程序的小壳，
# 真正的程序在 @aaif/goose-binary-linux-x64 里。这里不用 npm install，而是直接下那个程序包并核对校验值，原因：
#   1. 2026-12-31 查过，国内的 npm 转发（npmmirror）上 @aaif/goose-acp 有 1.64.0，但 linux 程序包只同步到 1.63.0。
#      程序包是「可选依赖」，npm install 找不到它也不报错，结果镜像里没有 goose，要到启动才发现。
#   2. 直接下包不用 Node，少拉一个基础镜像；校验值写死在脚本里，下错了、被换了都会当场停。
#   3. GitHub 的发布页在服务器上常常下不动，所以不走那边。
# 两个地址都不通时：把包事先放进 deploy/goose-dist/，脚本会直接用（见那里的 README）。
FROM ${PY_IMAGE} AS goose
ARG GOOSE_VERSION=1.64.0
ARG NPM_REGISTRY=https://registry.npmmirror.com,https://registry.npmjs.org
ARG GOOSE_SHA512=
COPY --from=goose-dist . /dist/
RUN NPM_REGISTRY="${NPM_REGISTRY}" GOOSE_SHA512="${GOOSE_SHA512}" \
    python /dist/fetch_goose.py --version "${GOOSE_VERSION}" --out /out/goose \
 && /out/goose --version

# ── 第二段：装 Python 依赖 ──
# uv.lock 里记的下载地址是官方 PyPI，照着它装（uv sync）会去连官方。
# 所以先把锁定的版本和校验值导成清单，再从清华源按清单装：版本和校验值仍然和 uv.lock 一模一样。
FROM ${PY_IMAGE} AS deps
ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
ARG UV_VERSION=0.13.5
ENV UV_LINK_MODE=copy UV_NO_CACHE=1
RUN pip install --no-cache-dir -i "${PIP_INDEX}" "uv==${UV_VERSION}"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project --format requirements-txt -o /tmp/requirements.txt \
 && uv venv /app/.venv --python /usr/local/bin/python \
 && uv pip install --python /app/.venv/bin/python --index-url "${PIP_INDEX}" --require-hashes -r /tmp/requirements.txt

# ── 第三段：运行用的镜像 ──
FROM ${PY_IMAGE}
# 备份数据库要用 pg_dump。不需要、或者 Debian 的源连不上时：--build-arg WITH_PG_CLIENT=0
ARG WITH_PG_CLIENT=1
ARG APT_MIRROR=mirrors.aliyun.com
RUN if [ "${WITH_PG_CLIENT}" = "1" ]; then \
      sed -i "s/deb.debian.org/${APT_MIRROR}/g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
      apt-get update && apt-get install -y --no-install-recommends postgresql-client \
      && rm -rf /var/lib/apt/lists/* && pg_dump --version; \
    fi

# 不用 root 跑。编号固定成 10001，挂卷时好对上
RUN groupadd -g 10001 rtqen \
 && useradd -u 10001 -g rtqen -m -d /home/rtqen -s /usr/sbin/nologin rtqen \
 && mkdir -p /app/data && chown -R rtqen:rtqen /app

WORKDIR /app
COPY --from=goose /out/goose /usr/local/bin/goose
COPY --from=deps /app/.venv /app/.venv
COPY pyproject.toml ./
COPY app ./app
# 系统自带的技能、每条对话都要守的规矩（仓库根的 skills/）。没有规矩的话对话会拒绝作答，所以装进镜像里
COPY --from=skills . ./skills
RUN chmod -R a+rX ./skills

# STEWARD_MCP_URL：goose 找我们自己的工具的地址。goose 和后端在同一个容器里，后端听 8080（代码里的默认值 8290 是本机开发用的）
# FORWARDED_ALLOW_IPS：信谁传来的 X-Forwarded-For（uvicorn 直接认这个环境变量，能写网段，逗号分开）。
#   默认只信本机；前面有 nginx 时要写成 nginx 所在那张网的网段（compose 里已经设好）。不要写 *：
#   跑代码的容器、各人的 goose 容器也连得到后端，谁都信就等于它们能冒充别的地址
ENV PATH=/app/.venv/bin:$PATH \
    SKILLS_DIR=/app/skills \
    STEWARD_MCP_URL=http://127.0.0.1:8080/mcp \
    FORWARDED_ALLOW_IPS=127.0.0.1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/rtqen \
    GOOSE_DISABLE_KEYRING=1

USER rtqen
# 上传的文件、每个人的 goose 数据和工作文件夹都放 /app/data，compose 里挂成卷
VOLUME /app/data
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=5s --start-period=40s --retries=6 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status == 200 else 1)"

# 只起一个进程：每个人的 goose 是后端自己管着的，多个进程会各管各的、互相看不见。
# --proxy-headers：前面有 nginx，按它传来的 X-Forwarded-For 记来访的地址（操作记录里的 IP）。信谁传来的看上面的 FORWARDED_ALLOW_IPS。
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
