#!/bin/sh
# 在公司服务器上、容器里，接真的公司模型试一遍。没在服务器上跑过。
# 在本文件所在的文件夹里执行：
#   docker run --rm -v "$PWD":/spike -w /spike docker.m.daocloud.io/library/node:22-slim sh server_test.sh
# 模型地址、模型名可以用环境变量改：-e MODEL_URL=... -e MODEL_NAME=...
set -e
MODEL_URL=${MODEL_URL:-http://172.17.0.1:8000}
MODEL_NAME=${MODEL_NAME:-meta-models/Muse-Glimmer-1.5-30B-NVFP4}
D=/tmp/goose-test; mkdir -p $D/goose $D/work

echo "== 1. 装 goose（走国内的 npm 转发）"
npm install --no-fund --no-audit --registry https://registry.npmmirror.com 2>&1 | tail -2
./node_modules/.bin/goose --version

echo "== 2. 起 goose，接 $MODEL_URL 的 $MODEL_NAME"
GOOSE_PATH_ROOT=$D/goose GOOSE_DISABLE_KEYRING=1 GOOSE_PROVIDER=openai \
OPENAI_HOST=$MODEL_URL OPENAI_API_KEY=x GOOSE_MODEL=$MODEL_NAME GOOSE_CONTEXT_LIMIT=1000000 \
GOOSE_MODE=auto GOOSE_SERVER__SECRET_KEY=probe-secret \
  ./node_modules/.bin/goose serve --port 13284 > $D/goose.log 2>&1 &
GP=$!
sleep 5

echo "== 3. 问一句话"
PROBE_TEXT="用一句话介绍你自己。" node probe.mjs 13284 probe-secret $D/work hello || true

echo "== 4. 让它跑命令（多步）"
PROBE_TEXT="先用命令看看当前文件夹里有什么，再新建一个 hello.txt 写上今天的日期，最后把文件内容读出来告诉我。" \
  node probe.mjs 13284 probe-secret $D/work tool || true
echo "-- 文件夹里实际有："; ls -la $D/work

echo "== 5. goose 的日志里有没有报错"
grep -i "error\|panic" $D/goose.log | tail -5 || true
echo "== 占内存（KB）"; grep VmRSS /proc/$GP/status || true
kill $GP
echo "== 结束。把上面全部贴回来。"
