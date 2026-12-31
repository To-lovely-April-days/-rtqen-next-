# 每人一个的 goose 容器用的镜像（GOOSE_RUNNER=docker 时，后端的 DockerRunner 用它给每个人起一个容器）。没构建过、没跑过。
#
# 里面只有三样：goose 这一个程序、一个普通用户、一个工作文件夹。不装 Python、Node、编译器、curl 这些工具。
# goose 直接从后端镜像里拿（那边已经下好并核对过校验值），所以要先把后端镜像构建出来：
#   docker compose -f docker-compose.yml -f docker-compose.docker-runner.yml --profile goose-image build goose-user
# 或者单独构建：docker build -t rtqen-goose-user deploy/goose-user
ARG SERVER_IMAGE=rtqen-server
ARG BASE_IMAGE=docker.m.daocloud.io/library/debian:trixie-slim

FROM ${SERVER_IMAGE} AS src

FROM ${BASE_IMAGE}
# 模型和管家都在内网、走 http，用不到证书；以后要连 https 的地址，再在这里装 ca-certificates
# 用户编号固定成 10001：后端起容器时给 /home/goose 挂的临时盘按这个编号设主人（app/goose/docker_runner.py）
RUN groupadd -g 10001 goose \
 && useradd -u 10001 -g goose -m -d /home/goose -s /usr/sbin/nologin goose \
 && mkdir -p /work/sessions /work/.goose/data \
 && touch /work/.goose/data/model_catalog \
 && chown -R goose:goose /work
# 上面那个空文件 model_catalog 占着 goose 放模型清单的地方，不让它换清单：换的时候会把自己锁死（app/goose/runner.py 的 block_model_catalog）
COPY --from=src /usr/local/bin/goose /usr/local/bin/goose
RUN /usr/local/bin/goose --version

ENV HOME=/home/goose \
    GOOSE_PATH_ROOT=/work/.goose \
    GOOSE_DISABLE_KEYRING=1
USER goose
WORKDIR /work
# 这个人的 goose 数据（/work/.goose）和每条对话的工作文件夹（/work/sessions/<对话编号>）都在 /work，每人挂一个自己的卷
VOLUME /work
EXPOSE 3284
# 密钥（GOOSE_SERVER__SECRET_KEY）、模型怎么接这些由启动它的后端用环境变量给，见 README
ENTRYPOINT ["/usr/local/bin/goose"]
CMD ["serve", "--host", "0.0.0.0", "--port", "3284"]
