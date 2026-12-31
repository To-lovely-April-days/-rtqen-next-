"""move.sh 的先后顺序：用一个假的 docker 命令记下它叫了什么。**没有在真的 Docker 上跑过。**"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

MIGRATE = Path(__file__).resolve().parents[1] / "migrate"
FAKE = r'''#!/usr/bin/env bash
echo "docker $*" >> "$LOG"
case "$1" in compose) echo "files $COMPOSE_FILE" >> "$LOG.files" ;; esac
a="$*"
case "$1" in
  ps)
    case "$a" in *service=server-*) [ -z "${GONE:-}" ] || exit 0 ;; esac
    case "$a" in
      *project=htagent*service=pg*) [ -n "${NO_OLD:-}" ] || echo htagent-pg-1 ;;
      *project=rtqen*service=pg*) echo rtqen-pg-1 ;;
      *project=rtqen*service=server*) echo rtqen-server-1 ;;
      *project=htagent*service=server-company*) echo htagent-server-company-1 ;;
      *project=htagent*service=server-hq*) echo htagent-server-hq-1 ;;
      *project=htagent*) echo "htagent-server-company-1  server-company" ;;
    esac ;;
  inspect)
    last="${@: -1}"
    case "$a" in
      *Networks*) [ "$last" = htagent-pg-1 ] && echo htagent_default || echo rtqen_default ;;
      *Mounts*) [ "$last" = htagent-server-hq-1 ] && echo -n htagent_hq-files || echo -n htagent_company-files ;;
      *Config.Env*) [ "$last" = htagent-pg-1 ] && echo 'POSTGRES_PASSWORD=old#p w' || echo POSTGRES_PASSWORD=new-pw ;;
      *config_files*) echo /srv/a.yml,/srv/b.yml ;;
      *ExitCode*) [ -n "${FAIL:-}" ] && echo 1 || echo 0 ;;
    esac ;;
  volume) case "$a" in *"${NOVOL:-none}"*) ;; *volume=company-files*) echo htagent_company-files ;; *volume=hq-files*) echo htagent_hq-files ;; esac ;;
  exec) case "$a" in *htagent_hq*) echo 1 ;; esac ;;
  create) prev=; for x in "$@"; do [ "$prev" = --env-file ] && cat "$x" >> "$LOG.env"; prev=$x; done ;;
  start) echo 报告; [ -z "${SLOW:-}" ] || sleep "$SLOW"; [ -z "${FAIL:-}" ] ;;
esac
'''


@pytest.fixture()
def run(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").write_text(FAKE)
    (tmp_path / "bin" / "docker").chmod(0o755)
    shutil.copytree(MIGRATE, tmp_path / "deploy" / "migrate", ignore=shutil.ignore_patterns("reports", "__pycache__"))
    env_file, log = tmp_path / "deploy" / ".env", tmp_path / "log"
    env_file.write_text("RAGFLOW_URL=http://x:9380\nRAGFLOW_API_KEY=k\n")

    def go(*args, answer="yes\n", **env):
        log.write_text("")
        p = subprocess.run(["bash", str(tmp_path / "deploy" / "migrate" / "move.sh"), *args], input=answer, text=True, capture_output=True,
                           env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "LOG": str(log), "MOVE_WAIT": "0", **env})
        return p, log.read_text()

    go.env_file, go.secrets = env_file, tmp_path / "log.env"
    return go


def test_rehearsal_uses_a_throwaway_database_and_leaves_the_rest_alone(run):
    p, log = run()
    assert p.returncode == 0, p.stderr
    made = [x for x in log.splitlines() if x.startswith("docker create")]
    assert len(made) == 2 and all("--count-files" in x and "/rtqen_try_" in x for x in made)
    assert "OLD_DB=htagent-pg-1/htagent " in made[0] and "htagent_company-files:/old-files:ro" in made[0] and "--merge" not in made[0]
    assert "OLD_DB=htagent-pg-1/htagent_hq " in made[1] and "htagent_hq-files:/old-files:ro" in made[1] and "--merge" in made[1]
    assert "DROP DATABASE IF EXISTS rtqen_try_" in log
    assert "compose" not in log.replace("com.docker.compose", "") and "RENAME" not in log
    # 口令只走临时文件，不在命令行、不在屏幕上；特殊字符原样
    assert "OLD_PASSWORD=old#p w\nNEW_PASSWORD=new-pw" in run.secrets.read_text()
    assert "old#p" not in log + p.stdout + p.stderr


def test_real_move_swaps_the_database(run):
    p, log = run("--real")
    assert p.returncode == 0, p.stderr
    order = ["docker compose stop web server", "RENAME TO rtqen_before_", "CREATE DATABASE rtqen OWNER", "docker create",
             "docker compose up -d --wait server web"]
    assert [log.index(x) for x in order] == sorted(log.index(x) for x in order)
    assert "--count-files" not in log and "DROP" not in log and "htagent-server" in p.stdout
    assert set((run.env_file.parent.parent / "log.files").read_text().splitlines()) == {"files /srv/a.yml:/srv/b.yml"}


def test_failed_move_puts_the_old_database_back(run):
    p, log = run("--real", FAIL="1")
    assert p.returncode != 0 and "已经换回来了" in p.stdout
    assert log.rindex("ALTER DATABASE rtqen RENAME TO rtqen_failed_") < log.rindex("RENAME TO rtqen\n")
    assert log.strip().splitlines()[-1] == "docker compose up -d server web" and "DROP" not in log


def test_refuses_when_not_ready(run):
    p, log = run("--real", answer="no\n")
    assert p.returncode == 1 and "RENAME" not in log and "compose stop" not in log
    run.env_file.write_text("# RAGFLOW_URL=\n")
    p, log = run("--real")
    assert p.returncode == 1 and "RAGFlow" in p.stderr and "RENAME" not in log
    p, log = run(NO_OLD="1")
    assert p.returncode == 1 and "老系统的数据库容器没有在跑" in p.stderr


def test_old_containers_already_removed(run):
    """老系统是用 docker compose down 停的：容器没了，卷还在。卷也找不到就不搬，不能悄悄漏掉原件。"""
    p, log = run(GONE="1")
    made = [x for x in log.splitlines() if x.startswith("docker create")]
    assert p.returncode == 0 and "htagent_company-files:/old-files" in made[0] and "htagent_hq-files:/old-files" in made[1]
    p, log = run("--real", GONE="1", NOVOL="company-files")
    assert p.returncode == 1 and "存原件的地方" in p.stderr and "compose stop" not in log


@pytest.mark.parametrize("sig", ["HUP", "TERM"])
def test_dropped_connection_or_kill_does_not_leave_it_half_way(run, sig):
    """断线：接着搬完。被叫停：换回去。"""
    import threading
    import time

    def hit():
        time.sleep(1.5)
        subprocess.run(["pkill", f"-{sig}", "-f", str(run.env_file.parent / "migrate" / "move.sh")])

    threading.Thread(target=hit).start()
    p, log = run("--real", SLOW="1.5")
    if sig == "HUP":
        assert p.returncode == 0 and "RENAME TO rtqen\n" not in log and "--wait" in log
    else:
        assert p.returncode != 0 and "RENAME TO rtqen\n" in log and log.strip().endswith("docker compose up -d server web")


def test_script_loads_when_mounted_at_the_root_of_a_container():
    """容器里挂在 /migrate：上面只有一层。"""
    for name in ("migrate_old.py", "old_rows.py"):
        assert "parents[2]" not in (MIGRATE / name).read_text(encoding="utf-8").replace("不能用 parents[2]", "")
