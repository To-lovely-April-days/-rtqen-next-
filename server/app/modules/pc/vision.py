"""看着截图问公司模型一句（电脑助手每一步）。

走公司模型的 OpenAI 兼容接口，图片按 ``image_url``（base64）放在消息里。地址和模型名默认跟对话模型走，
系统设置里单独填了 ``vision.url`` / ``vision.name`` 就用那个（和内置浏览器的「看画面」同一套设置）。

**现在的公司模型收不收图片、指位置准不准，还不知道**：没有连过真的。上线前在服务器上跑一遍老仓库的
``deploy/eval/locate_test.py``（给它模拟的软件界面，让它指按钮在哪，自动判分）。不收图片的话接口会回 400，
这里报 ``VisionDown``，电脑助手停下并请用户告诉管理员。
"""
from __future__ import annotations

import base64
from typing import Any

import httpx

from app.core import runtime_config
from app.core.db import session_scope
from app.modules.chat.service import in_thread
from app.tools import services
from app.tools.services import ModelDown, VisionDown

TIMEOUT_SECONDS = 100.0        # 和老系统一样：看一张图最多等这么久


def _endpoint() -> tuple[str, str, str]:
    """（地址，模型名，密钥）。"""
    with session_scope() as db:
        url, name, key = services._model_endpoint(db)
        vision_url = runtime_config.get_str(db, services.CONFIG_VISION_URL, "").strip().rstrip("/")
        vision_name = runtime_config.get_str(db, services.CONFIG_VISION_MODEL, "").strip()
    return vision_url or url, vision_name or name, key


async def ask(image: bytes, content_type: str, system: str, user: str, max_tokens: int) -> str:
    """规矩放 system，这一步的话和截图放 user；温度 0，回话要稳。

    模型不收图、接口连不上抛 ``VisionDown``；太久没回、服务报错、回的东西读不懂抛 ``ModelDown``。"""
    url, name, key = await in_thread(_endpoint)
    if not url:
        raise VisionDown("没有配置看图模型的地址")
    body: dict[str, Any] = {
        "model": name, "temperature": 0.0, "max_tokens": max_tokens, "stream": False,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "text", "text": user},
                {"type": "image_url", "image_url": {"url": f"data:{content_type};base64,{base64.b64encode(image).decode('ascii')}"}},
            ]},
        ],
    }
    # 这个模型不带思考强度时按最高的想：指位置给最低的就行，再多留些字给它想（想的也算在 max_tokens 里，不留的话答案会被挤掉）
    if "glimmer" in name.lower():
        body["reasoning_effort"] = "low"
        body["max_tokens"] = max_tokens + 1500
    data, headers = services.json_body(body)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        async with httpx.AsyncClient(transport=services.http_transport, trust_env=False,  # type: ignore[arg-type]
                                     timeout=httpx.Timeout(TIMEOUT_SECONDS, connect=8.0)) as client:
            resp = await client.post(f"{url}/chat/completions", content=data, headers=headers)
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout) as e:
        raise ModelDown(f"模型服务太久没有回应（{type(e).__name__}）") from e
    except httpx.HTTPError as e:
        raise VisionDown(f"看图接口连不上（{type(e).__name__}）") from e
    if resp.status_code in (400, 404, 422):
        raise VisionDown(f"模型不收图片（HTTP {resp.status_code}）。若用 vLLM，启动时去掉 --language-model-only。{resp.text[:160]}")
    try:
        resp.raise_for_status()
        return services._answer(resp)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        raise ModelDown(f"模型服务出错（{type(e).__name__}，HTTP {resp.status_code}）") from e
