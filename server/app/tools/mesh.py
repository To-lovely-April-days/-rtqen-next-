"""三维模型（STEP）的网页预览：浏览器看不了 STEP，要先转成三角网格（照搬老系统 ModelMeshService）。

转换在代码解释器里做（那里有 CadQuery）：把 STEP 当附件放进去，跑一段固定的代码（``data/mesh_script.txt``，从老系统原样拿来），
按面离散成三角形、把棱线取成折线，写成一个 JSON。第一次看时转（十几秒），结果存在本机磁盘上，以后直接取。
网格文件借 .csv 的名字带出来：沙箱只收固定几种扩展名，这样不用为加一种扩展名去重建沙箱镜像。

界面取网格的地址是「文件的下载地址 + /mesh」。这个地址由对话附件那一块接着（它核对是不是本人的文件、把转好的网格存起来），
转换这一步它留了口子 ``register_mesh_builder``：启动时 ``wire()`` 把这里的 ``build`` 登记上去。
"""
from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.db import session_scope
from app.core.errors import ApiError
from app.tools import services

log = logging.getLogger("rtqen.tools")

VERSION = 4          # 转换的做法改了（比如离散得更细）就加一，存着的旧网格不再用，下次看时重新转

MSG_UNAVAILABLE = "计算环境现在连不上，三维预览暂时看不了；模型文件可以照常下载。"
MSG_FAILED = "这个模型没能转成网页上能看的样子（转换没成功）；模型文件可以照常下载，用 CAD 软件打开。"


@lru_cache(maxsize=1)
def script() -> str:
    return (Path(__file__).parent / "data" / "mesh_script.txt").read_text(encoding="utf-8")


def convert(db: Session, step: bytes) -> tuple[bytes | None, str | None, bool]:
    """STEP → 网格 JSON。转不了时网格为 None，第二样是给人看的原因；第三样：计算环境连不上（等会儿再试可能就好）。"""
    return convert_at(services.sandbox_url(db), step)


def convert_at(sandbox_url: str, step: bytes) -> tuple[bytes | None, str | None, bool]:
    """同上，直接给计算环境的地址（不用数据库：转一次要十几秒到一百秒，这段时间不该占着连接）。"""
    try:
        run = services.sandbox_run(sandbox_url, script(), 100, [services.SandFile("model.step", step)])
    except services.ServiceDown:
        log.warning("三维预览：计算环境没连上")
        return None, MSG_UNAVAILABLE, True
    data = next((f.data for f in run.files if f.name == "mesh.csv"), None)
    if data is None or len(data) < 40:
        text = run.error or run.stdout
        log.warning("三维预览：模型没转成网格。%s", text[-800:])
        return None, MSG_FAILED, False
    return data, None, False


def build(step: bytes, file_name: str = "") -> bytes:
    """给对话附件那块用的：``build(STEP 的字节, 文件名) -> 网格 JSON 的字节``。转不了抛 ApiError（503 连不上 / 422 转不成）。"""
    with session_scope() as db:              # 只读一下计算环境的地址就放开连接，转换在外面做
        url = services.sandbox_url(db)
    data, error, unavailable = convert_at(url, step)
    if data is None:
        raise ApiError(503 if unavailable else 422, "SANDBOX_UNAVAILABLE" if unavailable else "MESH_FAILED", error or MSG_FAILED)
    return data


def wire() -> bool:
    """把转换接到对话附件那块的口子上。那一块没装、或者没有这个口子，返回 False。"""
    try:
        from app.modules.attachments import router as attachments_router
    except Exception:  # noqa: BLE001 那一块没装
        return False
    register = getattr(attachments_router, "register_mesh_builder", None)
    if not callable(register):
        return False
    register(build)
    return True
