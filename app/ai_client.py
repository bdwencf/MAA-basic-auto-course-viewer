from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

try:
    from maa.custom_action import CustomAction
except ImportError:  # Allows API-client unit tests without the Maa runtime.
    CustomAction = object  # type: ignore[misc,assignment]


class AIClientError(RuntimeError):
    """A user-facing error from an OpenAI-compatible vision API."""


@dataclass(frozen=True)
class AISettings:
    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    timeout: int = 45
    extra_headers: dict[str, str] | None = None

    @classmethod
    def from_mapping(cls, value: Any) -> "AISettings":
        if not isinstance(value, dict):
            return cls()
        headers = value.get("extra_headers", {})
        return cls(
            enabled=bool(value.get("enabled", False)),
            base_url=str(value.get("base_url", cls.base_url)).rstrip("/"),
            api_key=str(value.get("api_key", "")) or os.environ.get("AI_API_KEY", ""),
            model=str(value.get("model", cls.model)),
            timeout=max(5, int(value.get("timeout", cls.timeout))),
            extra_headers=headers if isinstance(headers, dict) else {},
        )


class AIClient:
    """Small dependency-free client for OpenAI-compatible vision endpoints.

    The API key is read from settings at runtime and is never logged or returned
    in error messages. Providers exposing `/chat/completions` can be used by
    changing `base_url` and `model`.
    """

    def __init__(self, settings: AISettings):
        self.settings = settings

    @property
    def configured(self) -> bool:
        return self.settings.enabled and bool(self.settings.api_key and self.settings.model)

    def list_models(self) -> list[str]:
        """Fetch model IDs from an OpenAI-compatible GET /models endpoint."""
        if not self.settings.api_key:
            raise AIClientError("请先填写 API Key")
        request = urllib.request.Request(
            f"{self.settings.base_url}/models",
            headers={"Authorization": f"Bearer {self.settings.api_key}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                payload = json.loads(response.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise AIClientError(f"模型列表请求失败（HTTP {exc.code}）：{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise AIClientError(f"无法获取模型列表：{exc}") from exc
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        models = sorted({str(row.get("id")) for row in rows if isinstance(row, dict) and row.get("id")})
        if not models:
            raise AIClientError("接口返回的模型列表为空")
        return models

    def test_connection(self) -> str:
        models = self.list_models()
        if self.settings.model not in models:
            raise AIClientError(f"API 可用，但模型 {self.settings.model!r} 不在返回列表中")
        return f"连接成功，模型可用：{self.settings.model}"

    def analyze_image(self, image_bytes: bytes, prompt: str) -> dict[str, Any]:
        if not self.settings.enabled:
            raise AIClientError("AI 功能未启用，请在 config/settings.json 的 ai.enabled 中开启")
        if not self.settings.api_key:
            raise AIClientError("未配置 AI API Key；建议使用环境变量 AI_API_KEY")

        encoded = base64.b64encode(image_bytes).decode("ascii")
        payload = {
            "model": self.settings.model,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是 GUI 自动化辅助模型。只返回 JSON，不要 Markdown。"
                        "允许 action 为 click、swipe、none。坐标必须是截图像素。"
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{encoded}"},
                        },
                    ],
                },
            ],
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.settings.api_key}"}
        headers.update(self.settings.extra_headers or {})
        request = urllib.request.Request(
            f"{self.settings.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise AIClientError(f"AI 服务返回 HTTP {exc.code}：{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AIClientError(f"AI 服务连接失败：{exc}") from exc

        try:
            result = json.loads(raw)
            content = result["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
            parsed = json.loads(str(content))
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise AIClientError("AI 返回的内容不是有效 JSON") from exc
        if not isinstance(parsed, dict):
            raise AIClientError("AI 返回 JSON 根节点必须是对象")
        return parsed


class AIAnalyzeAction(CustomAction):
    """Maa custom action adapter for an optional `AIAnalyze` Pipeline node."""

    def __init__(self, settings: AISettings):
        if CustomAction is not object:
            super().__init__()
        self.settings = settings

    def run(self, context, argv) -> bool:
        image = context.tasker.controller.cached_image
        if image is None or image.size == 0:
            return False
        from PIL import Image
        from io import BytesIO

        buffer = BytesIO()
        Image.fromarray(image[:, :, ::-1]).save(buffer, format="PNG")
        prompt = "请分析当前截图并返回 JSON：action=click 时提供 x,y；action=swipe 时提供 x1,y1,x2,y2,duration；无法判断时 action=none。"
        result = AIClient(self.settings).analyze_image(buffer.getvalue(), prompt)
        action = str(result.get("action", "none")).lower()
        controller = context.tasker.controller
        if action == "click":
            x, y = int(result["x"]), int(result["y"])
            return bool(controller.post_click(x, y).wait().succeeded)
        if action == "swipe":
            x1, y1 = int(result["x1"]), int(result["y1"])
            x2, y2 = int(result["x2"]), int(result["y2"])
            duration = int(result.get("duration", 300))
            return bool(controller.post_swipe(x1, y1, x2, y2, duration).wait().succeeded)
        return True
