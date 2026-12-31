"""首页的测试：假模型（不起 goose）、缓存每个用例清空、文件放临时目录。"""
import pytest

from tests.lit_tasks.fakes import model  # noqa: F401


@pytest.fixture(autouse=True)
def _home_isolation(model, tmp_path, monkeypatch):  # noqa: F811
    from app.modules.home import weather

    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "files"))
    yield
    weather.set_transport(None)
