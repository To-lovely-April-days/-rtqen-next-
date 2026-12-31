"""为你推荐的测试：假模型、假论文库、假下载，文件放临时目录，缓存每个用例清空。"""
import pytest

from tests.lit_tasks.fakes import model  # noqa: F401


@pytest.fixture(autouse=True)
def _discover_isolation(model, tmp_path, monkeypatch):  # noqa: F811
    from app.modules.lit_tasks import fetch, sources

    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "files"))
    yield
    sources.set_transport(None)
    fetch.set_fetcher(None)
