import base64
import json
from pathlib import Path

import httpx
import pytest

from creator_agent.video_explainer.client import Chat, Config, Endpoint

ENDPOINT = Endpoint(base_url="http://localhost:11434/v1/", model="test-vl")


def test_multimodal_chat_preserves_image_order(tmp_path, monkeypatch):
    images = [tmp_path / f"{index}.jpg" for index in (2, 1)]
    for image in images:
        image.write_bytes(image.name.encode())
    monkeypatch.setenv("VIDEO_EXPLAINER_API_KEY", "test-key")

    def respond(request):
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        msg = body["messages"][1]["content"]
        assert json.loads(msg[0]["text"]) == {"ids": ["F0002", "F0001"]}
        assert [base64.b64decode(row["image_url"]["url"].split(",")[1]) for row in msg[1:]] == [b"2.jpg", b"1.jpg"]
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"observations":[]}'}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert Chat(client, ENDPOINT)("看图", {"ids": ["F0002", "F0001"]}, images) == {"observations": []}


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (400, {"error": "model does not support images"}, "400"),
        (200, {"choices": [{"finish_reason": "length"}]}, "截断"),
        (200, {"choices": [{"message": {"content": "not json"}}]}, "JSON"),
        (200, {"choices": [{"message": {"content": "[]"}}]}, "JSON"),
        (200, {"error": "missing choices"}, "JSON"),
    ],
)
def test_rejects_unsupported_or_truncated_responses(status, body, error):
    def respond(request):
        assert isinstance(json.loads(request.content)["messages"][1]["content"], str)
        return httpx.Response(status, json=body)

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises((RuntimeError, ValueError), match=error),
    ):
        Chat(client, ENDPOINT)("整理剧情", {}, [])


def test_shipped_config_has_two_loopback_endpoints():
    config = Config.load(Path(__file__).resolve().parents[2] / "config/video-explainer.toml")
    assert config.vision.base_url.host == config.text.base_url.host == "127.0.0.1"
    assert config.vision.model != config.text.model
