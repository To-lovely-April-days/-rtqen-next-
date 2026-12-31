"""把给同事电脑用的 goose 程序包放到这个文件夹里（在服务器上跑一次；只用 Python 自带的库）。

用法：python3 fetch_goose_client.py                  三种电脑的都取
      python3 fetch_goose_client.py win32-x64       只取一种

已经放好的（或者在别的电脑上下好、拷进来的，名字是 goose-<平台>-1.64.0.tgz）只核对，不联网。
没有就按 NPM_REGISTRY 里写的地址挨个去下（逗号分开，前面的不行换后面的）。
核对的是官方 npm 仓库登记的 sha512，对不上就删掉、停下。

最后打印包里那个程序的大小和 SHA-256：客户端里写死的就是这两个数（client/internal/localgoose/pins.go），要一样。
"""
from __future__ import annotations

import base64
import hashlib
import os
import sys
import tarfile
import urllib.request
from pathlib import Path

VERSION = "1.64.0"
SHA512 = {
    "win32-x64": "Dx8fPFQI/P2K3QeW0UrCht8ZkAmIwRN/Kxt8nmOyXYoNi4BIajvCfsl7az4wxhf3qtpHhQQ3ZoM/pGCth5EuXg==",
    "darwin-arm64": "Y0hfv/cTAh5jNQ4aEI8mcK/aA9hbBzC4JAx0o12rgdbPc9VmurZUwxayLM6RSpUprxmnFTjjEAeVoNn85yPyyQ==",
    "darwin-x64": "Ar66gNiPNk8flAlKPyczQWc9C9aB0a0jpfo3qmwQ63mBTJFI5T9TkrQHssYcWTmH7IfWdckOjJReO8cs9zG6Sg==",
}
REGISTRIES = "https://registry.npmmirror.com,https://registry.npmjs.org"
BLOCK = 1024 * 1024


def sha512_b64(path: Path) -> str:
    h = hashlib.sha512()
    with path.open("rb") as f:
        while block := f.read(BLOCK):
            h.update(block)
    return base64.b64encode(h.digest()).decode()


def check(path: Path, platform: str, origin: str) -> None:
    got = sha512_b64(path)
    if got != SHA512[platform]:
        path.unlink()
        raise SystemExit(f"{platform} 的校验值对不上，已经删掉，不能用。\n  来源：{origin}\n  应为：{SHA512[platform]}\n  实际：{got}")


def download(platform: str, to: Path) -> None:
    pkg = f"goose-binary-{platform}"
    part = to.with_suffix(".part")
    errors = []
    for reg in [r.strip() for r in os.environ.get("NPM_REGISTRY", REGISTRIES).split(",") if r.strip()]:
        url = f"{reg.rstrip('/')}/@aaif/{pkg}/-/{pkg}-{VERSION}.tgz"
        print(f"下载 {url}", flush=True)
        try:
            with urllib.request.urlopen(url, timeout=600) as resp, part.open("wb") as f:  # noqa: S310 地址是我们自己拼的
                while block := resp.read(BLOCK):
                    f.write(block)
        except Exception as e:  # noqa: BLE001 一个地址不行就换下一个
            part.unlink(missing_ok=True)
            errors.append(f"{url}：{e}")
            continue
        check(part, platform, url)
        part.chmod(0o644)
        part.replace(to)                  # 核对过了才叫正式的名字：后端不会发出下了一半的
        return
    raise SystemExit("哪里都没下到：\n  " + "\n  ".join(errors)
                     + f"\n办法：在能上网的电脑上下载 {pkg}-{VERSION}.tgz，改名成 {to.name}，拷进 {to.parent}，再跑一遍。")


def program(path: Path, platform: str) -> tuple[int, str]:
    """包里那个程序的大小和 SHA-256。"""
    name = "package/bin/goose" + (".exe" if platform.startswith("win32") else "")
    with tarfile.open(path, mode="r:gz") as tar:
        try:
            f = tar.extractfile(name)
        except KeyError:
            f = None
        if f is None:
            raise SystemExit(f"{path.name} 里没有 {name}")
        h, size = hashlib.sha256(), 0
        while block := f.read(BLOCK):
            h.update(block)
            size += len(block)
    return size, h.hexdigest()


def main(argv: list[str], here: Path | None = None) -> None:
    here = here or Path(__file__).resolve().parent
    for platform in argv:
        if platform not in SHA512:
            raise SystemExit(f"没有「{platform}」这种，只有：{'、'.join(SHA512)}")
    for platform in argv or list(SHA512):
        path = here / f"goose-{platform}-{VERSION}.tgz"
        if path.is_file():
            check(path, platform, f"本地文件 {path}")
        else:
            download(platform, path)
        size, sha = program(path, platform)
        print(f"{platform}：放好了 {path.name}（{path.stat().st_size} 字节）\n  程序大小 {size}\n  程序 SHA-256 {sha}", flush=True)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
