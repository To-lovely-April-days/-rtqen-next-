"""把 goose 的 Linux 程序取到镜像里（构建镜像时跑，只用 Python 自带的库）。

用法：python fetch_goose.py --version 1.64.0 --out /out/goose

先找本文件夹里有没有事先放好的包（goose-binary-linux-x64-1.64.0.tgz），有就用它，不联网；
没有就按 NPM_REGISTRY 里写的地址挨个去下（逗号分开，前面的不行换后面的）。
下来的包要核对校验值，对不上就停，不会把来路不明的程序装进镜像。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import platform
import sys
import tarfile
import urllib.request
from pathlib import Path

# 官方 npm 仓库登记的校验值（sha512，base64）。换版本时要一起换，或用 GOOSE_SHA512 传进来
KNOWN_SHA512 = {
    ("1.64.0", "x64"): "9tLnuwZ/Md+SCLpaJ3ctU0UUC0PSquTdgopEw00qLLtJyQPTo9MAn6lr2OHMwGJ5SkFt9NpG7NGR/0RYm/MLKA==",
    ("1.64.0", "arm64"): "thlhYJQAFHKe5isMH5cafJ78ylAtT4yUwBIPspaJz4R0pmbiFQhi8KBL5EYJwdT3N36+jOnT3l3Cf4vGcBYwbg==",
}
ARCH = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}


def sha512_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha512(data).digest()).decode()


def load(name: str, here: Path, registries: list[str], pkg: str) -> tuple[bytes, str]:
    """返回（包的内容，从哪来的）。"""
    local = here / name
    if local.is_file():
        return local.read_bytes(), f"本地文件 {local}"
    errors = []
    for reg in registries:
        url = f"{reg.rstrip('/')}/@aaif/{pkg}/-/{name}"
        try:
            print(f"下载 {url}", flush=True)
            with urllib.request.urlopen(url, timeout=600) as resp:  # noqa: S310 地址是我们自己拼的
                return resp.read(), url
        except Exception as e:  # noqa: BLE001 一个地址不行就换下一个
            errors.append(f"{url}：{e}")
    raise SystemExit(
        "goose 的包哪里都没拿到：\n  " + "\n  ".join(errors)
        + f"\n办法：在能上网的电脑上下载 {name}，放进 deploy/goose-dist/ 再构建。"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--arch", default=None, help="x64 或 arm64；不写就按当前机器")
    args = ap.parse_args()

    machine = platform.machine().lower()
    arch = args.arch or ARCH.get(machine)
    if arch not in ("x64", "arm64"):
        raise SystemExit(f"不认识的机器类型：{machine}")

    want = os.environ.get("GOOSE_SHA512") or KNOWN_SHA512.get((args.version, arch))
    if not want:
        raise SystemExit(
            f"没有 goose {args.version}（{arch}）的校验值。请把 npm 仓库里这个包的 integrity"
            "（去掉开头的 sha512-）用 GOOSE_SHA512 传进来。"
        )

    pkg = f"goose-binary-linux-{arch}"
    name = f"{pkg}-{args.version}.tgz"
    registries = [r.strip() for r in os.environ.get(
        "NPM_REGISTRY", "https://registry.npmmirror.com,https://registry.npmjs.org").split(",") if r.strip()]
    data, origin = load(name, Path(__file__).resolve().parent, registries, pkg)

    got = sha512_b64(data)
    if got != want:
        raise SystemExit(f"校验值对不上，不用这个包。\n  来源：{origin}\n  应为：{want}\n  实际：{got}")

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        member = tar.extractfile("package/bin/goose")
        if member is None:
            raise SystemExit("包里没有 package/bin/goose")
        binary = member.read()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(binary)
    out.chmod(0o755)
    print(f"goose {args.version}（{arch}）已放到 {out}，{len(binary) // 1024 // 1024} MB，来源：{origin}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
