"""接 goose 这块要加的中间件：``GOOSE_RUNNER=docker`` 时挡住从 goose 容器那张网来的请求（只许碰工具入口和模型转发）。

建应用时由 ``app/main.py`` 调 ``install(app)``。它排在各块之后，所以套在最外面：先看来源地址，再轮到别的把关。
"""
from __future__ import annotations


def install(app) -> None:  # noqa: ANN001
    from app.goose import docker_runner

    docker_runner.install_gate(app)
