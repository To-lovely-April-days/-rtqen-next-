#!/usr/bin/env bash
# 把老系统（htagent）的数据搬进新系统（rtqen）。在公司服务器上跑：
#
#   bash migrate/move.sh          演练：真搬一遍到一个临时的库里，出报告，再把临时的库删掉。两边正在用的都不动
#   bash migrate/move.sh --real   真搬：新系统停几分钟，换上搬好的库，再起来
#
# 老系统的数据库只读着连，写不进去；老系统的原件文件夹也是只读挂的。
# 真搬之前新系统里的库不删，改个名字留着（rtqen_before_日期），搬坏了会自动换回来。
set -euo pipefail
cd "$(dirname "$0")/.."

REAL=0
case "${1:-}" in
  "") ;;
  --real) REAL=1 ;;
  *) echo "不认识：${1}。演练不用带参数，真搬带 --real"; exit 2 ;;
esac

say() { printf '\n── %s\n' "$*"; }
die() { printf '\n没有搬：%s\n' "$*" >&2; exit 1; }
one() { docker ps "$@" --format '{{.Names}}' | sed -n 1p; }
mark() { echo "label=com.docker.compose.$1"; }

OLD_PG=$(one --filter "$(mark project=htagent)" --filter "$(mark service=pg)")
[ -n "$OLD_PG" ] || die "老系统的数据库容器没有在跑。请把它起来（docker start 容器名），别的老容器不用起。"
NEW_PG=$(one --filter "$(mark project=rtqen)" --filter "$(mark service=pg)")
[ -n "$NEW_PG" ] || die "新系统的数据库容器没有在跑。先执行 docker compose up -d pg"
NEW_SERVER=$(one -a --filter "$(mark project=rtqen)" --filter "$(mark service=server)")
[ -n "$NEW_SERVER" ] || die "新系统的后端容器还没建过。先执行 docker compose up -d"

net_of() { docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}' "$1" | sed -n 1p; }
OLD_NET=$(net_of "$OLD_PG"); NEW_NET=$(net_of "$NEW_PG")
old_volume() {   # 老系统某个后端存原件的数据卷：先问容器（停着也查得到），容器删掉了就按名字找卷
  local c; c=$(one -a --filter "$(mark project=htagent)" --filter "$(mark service="$1")")
  if [ -z "$c" ]; then
    docker volume ls -q --filter "$(mark project=htagent)" --filter "$(mark volume="$2")" | sed -n 1p
    return 0
  fi
  docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{if .Name}}{{.Name}}{{else}}{{.Source}}{{end}}{{end}}{{end}}' "$c"
}
new_sql() { docker exec "$NEW_PG" psql -U rtqen -d postgres -v ON_ERROR_STOP=1 -qAt -c "$1"; }

rename_db() {   # 有人连着时改不了名：先请走，多试几次
  local i
  for i in 1 2 3 4 5; do
    new_sql "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$1' AND pid <> pg_backend_pid()" >/dev/null || true
    if new_sql "ALTER DATABASE $1 RENAME TO $2"; then return 0; fi
    sleep "${MOVE_WAIT:-1}"
  done
  return 1
}

HAS_HQ=$(docker exec "$OLD_PG" psql -U htagent -d postgres -qAt -c "SELECT 1 FROM pg_database WHERE datname = 'htagent_hq'")
OLD_FILES=$(old_volume server-company company-files)
[ -n "$OLD_FILES" ] || die "找不到老系统存原件的地方（数据卷 company-files）。"
OLD_HQ_FILES=
if [ "$HAS_HQ" = 1 ]; then
  OLD_HQ_FILES=$(old_volume server-hq hq-files)
  [ -n "$OLD_HQ_FILES" ] || die "找不到老系统总部那边存原件的地方（数据卷 hq-files）。"
fi
# 后端是带着哪几个 compose 文件起的，停和起的时候照样带上
FILES=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$NEW_SERVER" | tr , :)
if [ -n "$FILES" ]; then export COMPOSE_FILE="$FILES"; fi

STAMP=$(date +%Y%m%d_%H%M%S)
REPORTS="$PWD/migrate/reports"; mkdir -p "$REPORTS"; chmod 700 "$REPORTS"
JOB="rtqen-move-$STAMP"
SECRETS=$(mktemp); chmod 600 "$SECRETS"
TRY_DB="rtqen_try_$STAMP"
SWAPPED=0
STOPPED=0

finish() {
  local code=$?
  set +e
  rm -f "$SECRETS"
  docker rm -f "$JOB" >/dev/null 2>&1 || true
  if [ "$REAL" = 0 ]; then
    new_sql "DROP DATABASE IF EXISTS $TRY_DB" >/dev/null 2>&1 || echo "临时的库 $TRY_DB 没删掉，不影响使用。"
  elif [ "$SWAPPED" = 1 ] && [ "$code" != 0 ]; then
    say "没搬成，把新系统原来的库换回来"
    docker compose stop web server || true
    rename_db rtqen "rtqen_failed_$STAMP" 2>/dev/null || true
    if rename_db "rtqen_before_$STAMP" rtqen && docker compose up -d server web; then
      echo "已经换回来了，新系统和搬之前一样。"
    else
      echo "没能自动换回来。原来的库还在，叫 rtqen_before_${STAMP}，把上面的内容贴给我。"
    fi
  elif [ "$STOPPED" = 1 ] && [ "$code" != 0 ]; then
    docker compose up -d server web
  fi
  exit "$code"
}
trap finish EXIT
trap '' HUP PIPE              # 远程连接断了也接着搬完，不会停在半路
trap 'exit 130' INT TERM

# 口令直接从容器的设置里取，写进只有自己能读的临时文件交给搬数据的容器，不打印、不出现在命令行里
{
  printf 'OLD_PASSWORD='; docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$OLD_PG" | sed -n 's/^POSTGRES_PASSWORD=//p' | sed -n 1p
  printf 'NEW_PASSWORD='; docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$NEW_PG" | sed -n 's/^POSTGRES_PASSWORD=//p' | sed -n 1p
} > "$SECRETS"

move_one() {   # 老库名 老数据卷 新库名 其余参数……
  local db=$1 volume=$2 target=$3; shift 3
  local files=()
  # 两张网里都有叫 pg 的，所以一律用容器自己的名字，免得连错
  [ -n "$volume" ] && files=(-v "$volume:/old-files:ro")
  docker rm -f "$JOB" >/dev/null 2>&1 || true
  docker create --name "$JOB" --network "$NEW_NET" --volumes-from "$NEW_SERVER" ${files[@]+"${files[@]}"} \
    -v "$PWD/migrate:/migrate:ro" --env-file "$SECRETS" \
    -e "OLD_DB=$OLD_PG/$db" -e "NEW_DB=$NEW_PG/$target" --no-healthcheck \
    rtqen-server python /migrate/migrate_old.py --apply ${volume:+--files-from /old-files/files --files-to /app/data/files} "$@" >/dev/null
  docker network connect "$OLD_NET" "$JOB"
  docker start -a "$JOB" 2>&1 | tee -a "$REPORTS/$STAMP.txt" || true
  local code; code=$(docker inspect -f '{{.State.ExitCode}}' "$JOB")
  [ "$code" = 0 ] || { echo "搬 $db 时出错了，上面最后几行是原因。"; return 1; }
}

both() {   # 新库名 其余参数……
  local target=$1; shift
  say "搬公司的库"
  move_one htagent "$OLD_FILES" "$target" "$@"
  if [ "$HAS_HQ" = 1 ]; then
    say "搬总部的库"
    move_one htagent_hq "$OLD_HQ_FILES" "$target" --merge "$@"
  fi
}

if [ "$REAL" = 0 ]; then
  say "演练：搬进临时的库 ${TRY_DB}，原件只数不复制"
  new_sql "CREATE DATABASE $TRY_DB OWNER rtqen"
  both "$TRY_DB" --count-files
  say "演练完了。新老系统都没有动。报告在 deploy/migrate/reports/$STAMP.txt"
  exit 0
fi

grep -qE '^RAGFLOW_URL=.+' .env && grep -qE '^RAGFLOW_API_KEY=.+' .env \
  || die "知识库（RAGFlow）还没接上。先装好、在 .env 里填 RAGFLOW_URL 和 RAGFLOW_API_KEY，再真搬。"
BUSY=$(docker ps --filter "$(mark project=htagent)" --format '{{.Names}}  {{.Label "com.docker.compose.service"}}' | grep -E '  server-(company|hq)$' || true)
if [ -n "$BUSY" ]; then
  echo "老系统的后端还在跑："; echo "$BUSY"
  echo "从现在起在老系统里新做的东西不会带过来。"
fi
echo "真搬的时候新系统会停几分钟，它现在的库改名留着，换成搬过来的。新系统里已经试着做过的东西不会带进去。"
read -r -p "要开始就输入 yes 再回车：" answer
[ "$answer" = yes ] || die "你没有输入 yes。"

say "停下新系统"
STOPPED=1
docker compose stop web server
if ! rename_db rtqen "rtqen_before_$STAMP"; then
  die "新系统的库改不了名，什么都没动，马上把它起回来。"
fi
SWAPPED=1
new_sql "CREATE DATABASE rtqen OWNER rtqen"
both rtqen
say "启动新系统"
docker compose up -d --wait server web
SWAPPED=0; STOPPED=0
say "搬完了。用老系统的账号和密码登录新系统。报告在 deploy/migrate/reports/$STAMP.txt；搬之前的库留着，叫 rtqen_before_$STAMP"
