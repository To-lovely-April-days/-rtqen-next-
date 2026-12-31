"""一条对话能不能在同事的电脑上跑：开始作答之前先查好（``check_local``），不行直接回 409，不建对话、不改老对话。"""
from __future__ import annotations

import asyncio

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.goose.acp import AcpClosed
from app.modules.local_goose.link import FolderProblem, links


async def check_local(me: CurrentUser, stored: dict[str, str] | None, device_id: str | None) -> dict[str, str]:
    """``stored``：老对话存着的 {deviceId, deviceName, folder}；新对话给 None，``device_id`` 是界面说的那台。
    返回这条对话该用的 {deviceId, deviceName, folder}。"""
    want = stored["deviceId"] if stored else device_id
    where = {"deviceId": want, "deviceName": stored["deviceName"] if stored else None}
    link = links.of_user(me.id)
    if link is None:
        raise ApiError(409, "LOCAL_NOT_CONNECTED", "你的电脑没有连上，请在那台电脑上打开 RTQEN。", **where)
    if link.device_id != want:
        name = f"「{where['deviceName']}」" if where["deviceName"] else "另一台电脑"
        raise ApiError(409, "LOCAL_OTHER_DEVICE", f"这条对话在{name}上，请在那台电脑的 RTQEN 里接着问。", **where)
    try:
        folder = await link.folder(stored["folder"] if stored else None)
    except FolderProblem as e:
        if e.code == "FOLDER_GONE":
            raise ApiError(409, "LOCAL_FOLDER_GONE", "这条对话用的工作文件夹不在了，或者已经不能用。",
                           folder=stored["folder"] if stored else None) from None
        raise ApiError(409, "LOCAL_FOLDER_REQUIRED", "请先选一个工作文件夹。") from None
    except (AcpClosed, asyncio.TimeoutError):
        raise ApiError(409, "LOCAL_NOT_CONNECTED", "你的电脑没有回应，请稍后再试。", **where) from None
    return stored or {"deviceId": link.device_id, "deviceName": link.device_name, "folder": folder}
