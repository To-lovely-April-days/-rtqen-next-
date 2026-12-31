"""把规矩和技能放到同事电脑上：先收在内存里，再经那根线一次送过去（``LocalLink.put_files``）。

技能那块照旧用工作文件夹对象的三个动作，不知道文件其实不在后端。那头每次收到的都是「全部该有的」，
多出来的由客户端删，所以这里不用管删。"""
from __future__ import annotations

from app.goose.workdir import WorkdirError

MAX_FILE = 256 * 1024
MAX_FILES = 500
MAX_TOTAL = 8 * 1024 * 1024


class LinkWorkdir:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}

    def write_files(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            if name == ".goosehints":
                self.files["rules.md"] = text
            elif name.startswith(".agents/skills/"):
                if not name.endswith("/.rtqen"):             # 记号只在后端管的文件夹里有用
                    self.files[name[len(".agents/"):]] = text
            else:
                raise WorkdirError(f"本机助手那头只放规矩和技能，不放 {name}")
        sizes = [len(t.encode("utf-8")) for t in self.files.values()]
        if len(sizes) > MAX_FILES or sum(sizes) > MAX_TOTAL or max(sizes, default=0) > MAX_FILE:
            raise WorkdirError("技能太多或者太大，送不到同事的电脑上")

    def marked_dirs(self, sub: str, mark: str) -> list[str]:  # noqa: ARG002
        return []

    def remove_dirs(self, sub: str, names: list[str]) -> None:
        pass
