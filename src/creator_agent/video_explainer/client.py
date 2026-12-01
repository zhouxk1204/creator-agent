"""OpenAI-compatible local inference; the ordered images belong to one user turn."""

from __future__ import annotations

import base64
import json
import os
import tomllib
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class Endpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: HttpUrl
    model: str = Field(min_length=1)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vision: Endpoint
    text: Endpoint
    batch_size: int = Field(default=4, ge=1, le=16)
    timeout_seconds: float = Field(default=300, gt=0)

    @classmethod
    def load(cls, path: Path) -> Config:
        with path.open("rb") as f:
            return cls.model_validate(tomllib.load(f))


class Chat:
    def __init__(self, client: httpx.Client, endpoint: Endpoint):
        self.client = client
        self.endpoint = endpoint

    def __call__(self, system: str, payload: dict, images: list[Path]) -> dict:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        content = [{"type": "text", "text": text}]
        for path in images:
            jpeg = base64.b64encode(path.read_bytes()).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{jpeg}"}})
        url = f"{str(self.endpoint.base_url).rstrip('/')}/chat/completions"
        key = os.environ.get("VIDEO_EXPLAINER_API_KEY")
        try:
            response = self.client.post(
                url,
                json={
                    "model": self.endpoint.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": content if images else text},
                    ],
                    "temperature": 0.1,
                    "response_format": {"type": "json_object"},
                    "stream": False,
                },
                headers={"Authorization": f"Bearer {key}"} if key else {},
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"{self.endpoint.model} 返回 HTTP {exc.response.status_code}: {exc.response.text[:400]}"
            ) from exc
        except httpx.RequestError as exc:
            raise RuntimeError(f"无法调用 {self.endpoint.model} ({url})：{exc}；请检查本地模型服务和超时设置") from exc
        try:
            choice = response.json()["choices"][0]
            if choice.get("finish_reason") == "length":
                raise RuntimeError(f"{self.endpoint.model} 输出被截断；请增加服务上下文长度或减小 batch_size")
            answer = choice["message"]["content"]
            if not isinstance(answer, str):
                raise ValueError("message.content 不是字符串")
            result = json.loads(answer)
            if not isinstance(result, dict):
                raise ValueError("顶层必须是 JSON 对象")
            return result
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ValueError(f"{self.endpoint.model} 的响应不是预期的 JSON：{exc}") from exc
