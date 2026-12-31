#!/usr/bin/env python3
"""把打包要带的 goose 取到本机：macOS 两种芯片各一份、Windows 一份。build.sh 在 WITH_GOOSE=1 时叫它。

    tools/fetch_goose.py mac 放到哪个文件夹
    tools/fetch_goose.py windows 放到哪个文件夹

从 npm 仓库下（先国内转发，再官方），下来的包核对校验值，对不上就停。下不动时在别处下好
goose-binary-….tgz，放进 ~/.rtqen-build/goose/ 再跑，就不联网。已经取过、放好了的不再取。
版本要和公司服务器上的一样（deploy/goose-dist/fetch_goose.py），两边一起换。
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import sys
import tarfile
import urllib.request
from pathlib import Path

VERSION = "1.64.0"
CACHE = Path.home() / ".rtqen-build" / "goose"
# 系统 → [(包名, 包里的程序, 放好以后叫什么, 官方 npm 仓库登记的 sha512)]
PACKS = {
    "mac": [
        ("goose-binary-darwin-arm64", "bin/goose", "goose-arm64",
         "Y0hfv/cTAh5jNQ4aEI8mcK/aA9hbBzC4JAx0o12rgdbPc9VmurZUwxayLM6RSpUprxmnFTjjEAeVoNn85yPyyQ=="),
        ("goose-binary-darwin-x64", "bin/goose", "goose-amd64",
         "Ar66gNiPNk8flAlKPyczQWc9C9aB0a0jpfo3qmwQ63mBTJFI5T9TkrQHssYcWTmH7IfWdckOjJReO8cs9zG6Sg=="),
    ],
    "windows": [
        ("goose-binary-win32-x64", "bin/goose.exe", "goose.exe",
         "Dx8fPFQI/P2K3QeW0UrCht8ZkAmIwRN/Kxt8nmOyXYoNi4BIajvCfsl7az4wxhf3qtpHhQQ3ZoM/pGCth5EuXg=="),
    ],
}


def fetch(pkg: str) -> tuple[bytes, str]:
    name = f"{pkg}-{VERSION}.tgz"
    if (CACHE / name).is_file():
        return (CACHE / name).read_bytes(), str(CACHE / name)
    errors = []
    for reg in os.environ.get("NPM_REGISTRY", "https://registry.npmmirror.com,https://registry.npmjs.org").split(","):
        url = f"{reg.strip().rstrip('/')}/@aaif/{pkg}/-/{name}"
        try:
            print(f"下载 {url}", flush=True)
            with urllib.request.urlopen(url, timeout=600) as r:
                return r.read(), url
        except OSError as e:
            errors.append(f"{url}：{e}")
    raise SystemExit("goose 的包哪里都没拿到：\n  " + "\n  ".join(errors) + f"\n在别处下好 {name}，放进 {CACHE}/ 再来。")


def install(pkg: str, inside: str, name: str, want: str, out: Path) -> None:
    data, origin = fetch(pkg)
    got = base64.b64encode(hashlib.sha512(data).digest()).decode()
    if got != want:
        raise SystemExit(f"校验值对不上，不用这个包。\n  来源：{origin}\n  应为：{want}\n  实际：{got}")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        member = tar.extractfile(f"package/{inside}")
        if member is None:
            raise SystemExit(f"包里没有 {inside}")
        binary = member.read()
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / (name + ".new")
    tmp.write_bytes(binary)
    tmp.chmod(0o755)
    tmp.replace(out / name)
    print(f"{name}：{len(binary) // 1024 // 1024} MB，来源 {origin}")


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in PACKS:
        raise SystemExit(__doc__)
    out = Path(sys.argv[2])
    for pkg, inside, name, want in PACKS[sys.argv[1]]:
        if not (out / name).is_file():
            install(pkg, inside, name, want, out)


if __name__ == "__main__":
    main()
