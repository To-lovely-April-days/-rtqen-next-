#!/bin/sh
# 起假模型、假工具、一份 goose。用法：sh run.sh <数据目录> [goose 端口]
# 停掉：kill $(cat <数据目录>/*.pid)
D=${1:?要给一个数据目录}; PORT=${2:-13284}
mkdir -p "$D/goose" "$D/work"
python3 fake_model.py 18000 > "$D/fake.log" 2>&1 & echo $! > "$D/fake.pid"
uv run --with "mcp<2" python fake_tools.py 18100 > "$D/tools.log" 2>&1 & echo $! > "$D/tools.pid"
GOOSE_PATH_ROOT="$D/goose" GOOSE_DISABLE_KEYRING=1 GOOSE_PROVIDER=openai \
OPENAI_HOST=http://127.0.0.1:18000 OPENAI_API_KEY=x GOOSE_MODEL=fake-model \
GOOSE_MODE=${GOOSE_MODE:-approve} GOOSE_SERVER__SECRET_KEY=probe-secret \
  ./node_modules/.bin/goose serve --port "$PORT" > "$D/goose.log" 2>&1 & echo $! > "$D/goose.pid"
