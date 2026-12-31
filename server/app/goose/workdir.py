"""一条对话的工作文件夹（goose 会话的 cwd）：往里放文件、清掉不该有的。

工作文件夹在哪，看 goose 是怎么跑的：

- 本机进程（``LocalProcessRunner``）：就是后端这台机器上的一个文件夹，直接读写（``LocalWorkdir``）。
- 每人一个容器（``DockerRunner``）：在那个人容器里的卷上（``/work/sessions/<对话编号>``），后端自己的磁盘上没有这个文件夹，
  只能经 Docker 放进去（``ContainerWorkdir``：文件打成 tar 用 ``put_archive`` 送进去，清理用 ``exec_run``）。
  **这一条没有在真的 Docker 上跑过**，只用假的容器测过（tests/goose/test_workdir.py）。

技能和规矩（``app/modules/skills/service.py``）只通过这里的三个动作碰工作文件夹，不自己拼路径。
"""
from __future__ import annotations

import io
import logging
import re
import shutil
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger("rtqen.goose.workdir")

# 容器镜像里 goose 那个用户的编号（deploy/goose-user/Dockerfile 里固定的）；问不到容器时用它
GOOSE_UID = 10001
GOOSE_GID = 10001


class WorkdirError(Exception):
    """工作文件夹里的东西没放成。话是给日志看的。"""


@runtime_checkable
class Workdir(Protocol):
    """一条对话的工作文件夹。路径都是相对它的、用正斜杠。"""

    def write_files(self, files: dict[str, str]) -> None:
        """把这些文本文件放进去（上级文件夹没有就建）。放不成抛 ``WorkdirError``。"""

    def marked_dirs(self, sub: str, mark: str) -> list[str]:
        """``sub`` 下面哪些子文件夹里有名叫 ``mark`` 的记号文件：返回子文件夹的名字。"""

    def remove_dirs(self, sub: str, names: list[str]) -> None:
        """删掉 ``sub`` 下面这几个子文件夹。"""


def _rel(path: str) -> PurePosixPath:
    """只认工作文件夹里面的相对路径。"""
    p = PurePosixPath(path)
    if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
        raise WorkdirError(f"不是工作文件夹里的路径：{path}")
    return p


def _plain_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name) or name in (".", ".."):
        raise WorkdirError(f"文件夹名字里有不能用的字符：{name}")
    return name


class LocalWorkdir:
    """后端这台机器上的文件夹。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def __repr__(self) -> str:
        return f"LocalWorkdir({str(self.path)!r})"

    def write_files(self, files: dict[str, str]) -> None:
        try:
            for name, text in files.items():
                f = self.path.joinpath(*_rel(name).parts)
                f.parent.mkdir(parents=True, exist_ok=True)
                try:
                    same = f.read_text(encoding="utf-8") == text
                except (OSError, ValueError):
                    same = False
                if not same:                      # 内容变了才重写
                    f.write_text(text, encoding="utf-8")
        except OSError as e:
            raise WorkdirError(f"往工作文件夹 {self.path} 里写文件没成：{e}") from e

    def marked_dirs(self, sub: str, mark: str) -> list[str]:
        root = self.path.joinpath(*_rel(sub).parts)
        try:
            return sorted(d.name for d in root.iterdir() if d.is_dir() and (d / mark).exists())
        except FileNotFoundError:
            return []
        except OSError as e:
            raise WorkdirError(f"看不了工作文件夹 {root}：{e}") from e

    def remove_dirs(self, sub: str, names: list[str]) -> None:
        root = self.path.joinpath(*_rel(sub).parts)
        for name in names:
            shutil.rmtree(root / _plain_name(name), ignore_errors=True)


class ContainerWorkdir:
    """某个人的 goose 容器里的文件夹（在卷上，后端这边摸不到）。``container`` 是 docker SDK 的容器对象。"""

    def __init__(self, container: Any, path: str | PurePosixPath) -> None:
        self.container = container
        self.path = PurePosixPath(str(path))
        if not self.path.is_absolute():
            raise WorkdirError(f"容器里的工作文件夹要给完整路径：{path}")

    def __repr__(self) -> str:
        return f"ContainerWorkdir({getattr(self.container, 'name', '?')!r}, {str(self.path)!r})"

    def _exec(self, cmd: list[str]) -> tuple[int, str]:
        try:
            code, out = self.container.exec_run(cmd, user="goose")[:2]
        except Exception as e:  # noqa: BLE001 docker 的各种错都算没办成
            raise WorkdirError(f"在容器 {getattr(self.container, 'name', '?')} 里执行 {cmd[0]} 没成：{e}") from e
        if isinstance(out, (bytes, bytearray)):
            out = bytes(out).decode("utf-8", "replace")
        return int(code if code is not None else -1), str(out or "")

    def _owner(self) -> tuple[int, int]:
        """容器里 goose 用户的编号（tar 里的文件按它设主人）。问过一次就记在容器对象上。"""
        cached = getattr(self.container, "_rtqen_owner", None)
        if cached:
            return cached
        owner = (GOOSE_UID, GOOSE_GID)
        try:
            code, out = self._exec(["sh", "-c", "id -u; id -g"])
            nums = out.split()
            if code == 0 and len(nums) == 2 and all(n.isdigit() for n in nums):
                owner = (int(nums[0]), int(nums[1]))
        except WorkdirError:
            pass
        try:
            self.container._rtqen_owner = owner
        except Exception:  # noqa: BLE001 记不上就下次再问
            pass
        return owner

    def write_files(self, files: dict[str, str]) -> None:
        if not files:
            return
        uid, gid = self._owner()
        now = int(time.time())
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
            made: set[PurePosixPath] = set()
            for name in sorted(files):
                rel = _rel(name)
                for parent in reversed(rel.parents):
                    if parent == PurePosixPath(".") or parent in made:
                        continue
                    made.add(parent)
                    d = tarfile.TarInfo(str(parent))
                    d.type, d.mode, d.uid, d.gid, d.mtime = tarfile.DIRTYPE, 0o755, uid, gid, now
                    tar.addfile(d)
                data = files[name].encode("utf-8")
                info = tarfile.TarInfo(str(rel))
                info.size, info.mode, info.uid, info.gid, info.mtime = len(data), 0o644, uid, gid, now
                tar.addfile(info, io.BytesIO(data))
        try:
            ok = self.container.put_archive(str(self.path), buf.getvalue())
        except Exception as e:  # noqa: BLE001
            raise WorkdirError(f"往容器 {getattr(self.container, 'name', '?')} 的 {self.path} 里放文件没成：{e}") from e
        if ok is False:
            raise WorkdirError(f"往容器 {getattr(self.container, 'name', '?')} 的 {self.path} 里放文件没成（Docker 没收）。")

    def marked_dirs(self, sub: str, mark: str) -> list[str]:
        root = self.path / _rel(sub)
        _plain_name(mark)
        script = 'cd "$1" 2>/dev/null || exit 0; for d in */; do [ -e "${d}$2" ] && printf "%s\\n" "${d%/}"; done; exit 0'
        code, out = self._exec(["sh", "-c", script, "sh", str(root), mark])
        if code != 0:
            raise WorkdirError(f"看不了容器里的 {root}（退出码 {code}）：{out.strip()[:200]}")
        return sorted(line for line in out.splitlines() if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", line))

    def remove_dirs(self, sub: str, names: list[str]) -> None:
        if not names:
            return
        root = self.path / _rel(sub)
        code, out = self._exec(["rm", "-rf", "--", *[str(root / _plain_name(n)) for n in names]])
        if code != 0:
            raise WorkdirError(f"容器里的 {root} 没清干净（退出码 {code}）：{out.strip()[:200]}")


def as_workdir(cwd: Any) -> Workdir:
    """已经是工作文件夹对象就原样用；给的是本机路径就当本机文件夹。"""
    if isinstance(cwd, (LocalWorkdir, ContainerWorkdir)) or (not isinstance(cwd, (str, Path, PurePosixPath))
                                                             and isinstance(cwd, Workdir)):
        return cwd
    return LocalWorkdir(cwd)


def workdir_of(inst: Any, session_name: str) -> Workdir:
    """这份 goose 里某条对话的工作文件夹（没有就建）。容器里的 goose 给容器里的，本机的给本机的。

    以后 goose 实例自己带了 ``workdir(name)`` 就用它的。"""
    own = getattr(inst, "workdir", None)
    if callable(own):
        return own(session_name)
    path = inst.session_dir(session_name)
    container = getattr(inst, "container", None)
    if container is not None:
        return ContainerWorkdir(container, path)
    if not isinstance(path, (str, Path)):
        # 不是本机路径、又没有容器可放：宁可报错，也不往后端自己的磁盘上写一份 goose 看不到的
        raise WorkdirError(f"工作文件夹 {path} 不在后端这台机器上，也没有可以放进去的容器。")
    return LocalWorkdir(path)
