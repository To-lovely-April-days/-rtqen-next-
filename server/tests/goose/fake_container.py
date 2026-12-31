"""假的 goose 容器：容器里的根目录落在一个临时文件夹上，``put_archive`` 真的解包、``exec_run`` 里的 sh 脚本真的跑。

测「工作文件夹在容器里」这条路用（app/goose/workdir.py 的 ContainerWorkdir）。只认我们用到的那几条命令。
"""
from __future__ import annotations

import io
import shutil
import subprocess
import tarfile
from pathlib import Path


class FakeContainer:
    def __init__(self, root: Path, name: str = "rtqen-goose-test") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.name = name
        self.execs: list[tuple[list[str], str | None]] = []
        self.archives: list[tuple[str, list[tarfile.TarInfo]]] = []
        self.broken = ""              # 不为空：put_archive 抛这句话（卷写不了、容器没了）

    def host(self, path: str) -> Path:
        """容器里的路径在这台机器上落在哪。"""
        return self.root / str(path).lstrip("/")

    def exec_run(self, cmd, user=None):  # noqa: ANN001, ANN201
        cmd = list(cmd)
        self.execs.append((cmd, user))
        if cmd[:2] == ["mkdir", "-p"]:
            self.host(cmd[2]).mkdir(parents=True, exist_ok=True)
            return (0, b"")
        if cmd[:3] == ["rm", "-rf", "--"]:
            for p in cmd[3:]:
                shutil.rmtree(self.host(p), ignore_errors=True)
            return (0, b"")
        if cmd[:2] == ["sh", "-c"] and cmd[2].startswith("id -u"):
            return (0, b"10001\n10001\n")
        if cmd[:2] == ["sh", "-c"]:                      # 列出带记号的子文件夹：脚本原样用真的 sh 跑，只把路径换到临时文件夹
            r = subprocess.run(["sh", "-c", cmd[2], cmd[3], str(self.host(cmd[4])), *cmd[5:]],
                               capture_output=True, timeout=20, check=False)
            return (r.returncode, r.stdout + r.stderr)
        raise AssertionError(f"假容器不认识这条命令：{cmd}")

    def put_archive(self, path, data):  # noqa: ANN001, ANN201
        if self.broken:
            raise RuntimeError(self.broken)
        target = self.host(path)
        if not target.is_dir():
            raise RuntimeError(f"No such container:path: {self.name}:{path}")     # Docker 也是这样：目标文件夹得先有
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            members = tar.getmembers()
            self.archives.append((str(path), members))
            tar.extractall(target, filter="data")
        return True
