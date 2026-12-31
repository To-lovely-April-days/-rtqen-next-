"""工作文件夹：本机的直接写；容器里的经 Docker 送进去（假容器，真的解包、真的跑 sh 脚本）。"""
from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from app.goose.docker_runner import ContainerInstance
from app.goose.runner import GooseInstance
from app.goose.workdir import ContainerWorkdir, LocalWorkdir, WorkdirError, as_workdir, workdir_of
from tests.goose.fake_container import FakeContainer


def container_instance(tmp_path, container) -> ContainerInstance:
    inst = ContainerInstance(user_key="u1", ws_url="ws://x", http_url="http://x",
                             root_dir=Path("/work/.goose"), work_dir=Path("/work/sessions"))
    inst.container = container
    return inst


def test_local_workdir_writes_lists_and_removes(tmp_path):
    wd = LocalWorkdir(tmp_path / "w")
    wd.write_files({".goosehints": "规矩\n", ".agents/skills/a/SKILL.md": "甲", ".agents/skills/a/.rtqen": "",
                    ".agents/skills/b/SKILL.md": "乙"})
    assert (tmp_path / "w" / ".goosehints").read_text(encoding="utf-8") == "规矩\n"
    assert wd.marked_dirs(".agents/skills", ".rtqen") == ["a"]            # b 没有记号：不是我们写的
    assert wd.marked_dirs("没有这个文件夹", ".rtqen") == []
    wd.remove_dirs(".agents/skills", ["a"])
    assert not (tmp_path / "w" / ".agents" / "skills" / "a").exists() and (tmp_path / "w" / ".agents" / "skills" / "b").exists()


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x", "a/../../x", ""])
def test_paths_outside_the_workdir_are_refused(tmp_path, bad):
    with pytest.raises(WorkdirError):
        LocalWorkdir(tmp_path).write_files({bad: "x"})
    with pytest.raises(WorkdirError):
        ContainerWorkdir(FakeContainer(tmp_path / "c"), "/work/sessions/s1").write_files({bad: "x"})
    with pytest.raises(WorkdirError):
        LocalWorkdir(tmp_path).remove_dirs("sub", ["../x"])


def test_instance_in_a_container_gets_a_container_workdir(tmp_path):
    c = FakeContainer(tmp_path / "c")
    wd = workdir_of(container_instance(tmp_path, c), "abc")
    assert isinstance(wd, ContainerWorkdir) and wd.path == PurePosixPath("/work/sessions/abc")
    assert c.host("/work/sessions/abc").is_dir()                          # 文件夹是容器里建的
    local = GooseInstance(user_key="u", ws_url="", http_url="", root_dir=tmp_path / "r", work_dir=tmp_path / "work")
    assert isinstance(workdir_of(local, "abc"), LocalWorkdir) and (tmp_path / "work" / "abc").is_dir()
    assert as_workdir(wd) is wd and isinstance(as_workdir(tmp_path), LocalWorkdir)


def test_container_instance_without_a_container_never_falls_back_to_the_backend_disk(tmp_path):
    inst = container_instance(tmp_path, None)
    with pytest.raises(WorkdirError):
        workdir_of(inst, "abc")


def test_container_workdir_puts_files_into_the_container_owned_by_goose(tmp_path):
    c = FakeContainer(tmp_path / "c")
    wd = workdir_of(container_instance(tmp_path, c), "s1")
    wd.write_files({".goosehints": "规矩\n", ".agents/skills/a/SKILL.md": "甲", ".agents/skills/a/.rtqen": ""})
    inside = c.host("/work/sessions/s1")
    assert (inside / ".goosehints").read_text(encoding="utf-8") == "规矩\n"
    assert (inside / ".agents" / "skills" / "a" / "SKILL.md").read_text(encoding="utf-8") == "甲"
    path, members = c.archives[-1]
    assert path == "/work/sessions/s1"
    assert all((m.uid, m.gid) == (10001, 10001) for m in members)        # 主人是容器里的 goose，不是 root
    assert {m.name for m in members if m.isdir()} == {".agents", ".agents/skills", ".agents/skills/a"}
    assert all(user == "goose" for _, user in c.execs)                    # 容器里执行的命令都不用 root
    assert not (tmp_path / "work").exists() and not Path("/work/sessions/s1").exists()   # 后端自己的磁盘上没有写


def test_container_workdir_lists_marked_dirs_and_removes_them(tmp_path):
    c = FakeContainer(tmp_path / "c")
    wd = workdir_of(container_instance(tmp_path, c), "s1")
    assert wd.marked_dirs(".agents/skills", ".rtqen") == []               # 还没有这个文件夹
    wd.write_files({".agents/skills/a/.rtqen": "", ".agents/skills/b-2/.rtqen": "", ".agents/skills/mine/SKILL.md": "x"})
    assert wd.marked_dirs(".agents/skills", ".rtqen") == ["a", "b-2"]
    wd.remove_dirs(".agents/skills", ["a"])
    assert wd.marked_dirs(".agents/skills", ".rtqen") == ["b-2"]
    assert c.host("/work/sessions/s1/.agents/skills/mine/SKILL.md").is_file()
    with pytest.raises(WorkdirError):
        wd.remove_dirs(".agents/skills", ["x; rm -rf /"])


def test_container_failures_are_errors_not_silence(tmp_path):
    c = FakeContainer(tmp_path / "c")
    wd = workdir_of(container_instance(tmp_path, c), "s1")
    c.broken = "container rootfs is marked read-only"
    with pytest.raises(WorkdirError, match="read-only"):
        wd.write_files({".goosehints": "x"})
