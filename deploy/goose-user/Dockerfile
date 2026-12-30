# 每人一个的 goose 容器用的镜像（给以后的「每人一个容器」那种跑法用）。没构建过、没跑过。
#
# 里面只有三样：goose 这一个程序、一个普通用户、一个工作文件夹。不装 Python、Node、编译器、curl 这些工具。
# goose 直接从后端镜像里拿（那边已经下好并核对过校验值），所以要先把后端镜像构建出来：
#   docker build -t rtqen-goose-user deploy/goose-user
ARG SERVER_IMAGE=rtqen-server
ARG BASE_IMAGE=docker.m.daocloud.io/library/debian:trixie-slim

FROM ${SERVER_IMAGE} AS src

FROM ${BASE_IMAGE}
# 模型和管家都在内网、走 http，用不到证书；以后要连 https 的地址，再在这里装 ca-certificates
RUN groupadd -g 10001 goose \
 && useradd -u 10001 -g goose -m -d /home/goose -s /usr/sbin/nologin goose \
 && mkdir -p /work && chown goose:goose /work
COPY --from=src /usr/local/bin/goose /usr/local/bin/goose
RUN /usr/local/bin/goose --version

ENV HOME=/home/goose \
    GOOSE_PATH_ROOT=/work/.goose \
    GOOSE_DISABLE_KEYRING=1
USER goose
WORKDIR /work
# 这个人的 goose 数据（/work/.goose）和工作文件都在 /work，每人挂一个自己的卷
VOLUME /work
EXPOSE 3284
# 密钥（GOOSE_SERVER__SECRET_KEY）、模型地址这些由启动它的管家用环境变量给，见 README
ENTRYPOINT ["/usr/local/bin/goose"]
CMD ["serve", "--host", "0.0.0.0", "--port", "3284"]
