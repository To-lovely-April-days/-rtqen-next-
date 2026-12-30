ARG NODE_IMAGE=docker.m.daocloud.io/library/node:22-alpine
ARG NGINX_IMAGE=docker.m.daocloud.io/library/nginx:1.27-alpine
# 界面的镜像：先把界面打包成静态文件，再用 nginx 发出去，同时把 /api/ 转给后端。
# 基础镜像默认走国内的 daocloud；这两个镜像老系统也在用，服务器上一般已经有了，不用再拉。
FROM ${NODE_IMAGE} AS build
WORKDIR /app
# npm 默认走国内的转发（npmmirror）；在外网构建可以 --build-arg NPM_REGISTRY=https://registry.npmjs.org
ARG NPM_REGISTRY=https://registry.npmmirror.com
RUN npm config -g set registry ${NPM_REGISTRY} && npm i -g pnpm@10
COPY package.json pnpm-lock.yaml ./
RUN pnpm config set registry ${NPM_REGISTRY} && pnpm install --frozen-lockfile
COPY . .
RUN pnpm build

FROM ${NGINX_IMAGE}
COPY --from=build /app/dist /usr/share/nginx/html
# nginx 官方镜像启动时会把 templates/*.template 里的 ${API_TARGET} 换成环境变量的值，
# $host、$uri 这类 nginx 自己的变量原样保留。
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
# 后端在 compose 里叫 server，容器里听 8080
ENV API_TARGET=http://server:8080
EXPOSE 80
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=6 \
  CMD wget -q -O /dev/null http://127.0.0.1/index.html || exit 1
