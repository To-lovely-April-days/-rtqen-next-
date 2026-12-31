"""取「给同事电脑下载的 goose」的脚本、nginx 里那根线的设置。不联网。"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import re
import tarfile
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
ROOT = DEPLOY.parent


@pytest.fixture()
def tool():
    spec = importlib.util.spec_from_file_location("fetch_goose_client", DEPLOY / "goose-client" / "fetch_goose_client.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def package(name: str, data: bytes) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_same_checksums_as_the_contract_and_the_backend_names(tool):
    from app.modules.local_goose.link import GOOSE_VERSION, PLATFORMS

    doc = (ROOT / "docs" / "本机助手接口.md").read_text(encoding="utf-8")
    assert set(tool.SHA512) == set(PLATFORMS) and tool.VERSION == GOOSE_VERSION
    for platform, sha in tool.SHA512.items():
        assert f"| `{platform}` | `{sha}` |" in doc
        assert len(base64.b64decode(sha)) == 64


def test_local_file_is_checked_and_a_bad_one_is_deleted(tool, tmp_path, capsys, monkeypatch):
    path = tmp_path / "goose-win32-x64-1.64.0.tgz"
    path.write_bytes(package("package/bin/goose.exe", b"program"))
    with pytest.raises(SystemExit, match="校验值对不上"):
        tool.main(["win32-x64"], tmp_path)
    assert not path.exists()
    data = package("package/bin/goose.exe", b"program")
    monkeypatch.setitem(tool.SHA512, "win32-x64", base64.b64encode(hashlib.sha512(data).digest()).decode())
    path.write_bytes(data)
    tool.main(["win32-x64"], tmp_path)
    out = capsys.readouterr().out
    assert "程序大小 7" in out and hashlib.sha256(b"program").hexdigest() in out


def test_download_falls_back_and_only_keeps_what_checks_out(tool, tmp_path, monkeypatch):
    data = package("package/bin/goose", b"mac")
    good, bad = tmp_path / "good", tmp_path / "bad"
    for reg, body in ((good, data), (bad, b"else")):
        f = reg / "@aaif/goose-binary-darwin-arm64/-/goose-binary-darwin-arm64-1.64.0.tgz"
        f.parent.mkdir(parents=True)
        f.write_bytes(body)
    monkeypatch.setitem(tool.SHA512, "darwin-arm64", base64.b64encode(hashlib.sha512(data).digest()).decode())
    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.setenv("NPM_REGISTRY", bad.as_uri())
    with pytest.raises(SystemExit, match="校验值对不上"):
        tool.main(["darwin-arm64"], here)
    assert list(here.iterdir()) == []
    monkeypatch.setenv("NPM_REGISTRY", f"{(tmp_path / '没有').as_uri()},{good.as_uri()}")
    tool.main(["darwin-arm64"], here)
    assert [p.name for p in here.iterdir()] == ["goose-darwin-arm64-1.64.0.tgz"]


def test_unknown_platform(tool):
    with pytest.raises(SystemExit, match="没有"):
        tool.main(["linux-x64"])


def test_nginx_link_location_is_the_api_one_plus_upgrade():
    conf = (ROOT / "web" / "nginx.conf.template").read_text(encoding="utf-8")

    def lines(head: str) -> set[str]:
        body = re.search(re.escape(head) + r" \{(.*?)\n    \}", conf, re.S).group(1)
        return {x.strip() for x in body.splitlines() if x.strip() and not x.strip().startswith("#")}
    link, api = lines("location = /api/local-goose/link"), lines("location /api/")
    assert api - link == {'proxy_set_header Connection "";'}
    assert link - api == {"proxy_set_header Upgrade $http_upgrade;", 'proxy_set_header Connection "upgrade";'}
