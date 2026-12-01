"""Exercise the CLI from actual MP4 bytes to narration; only the two model endpoints are fakes."""

import base64
import json
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from creator_agent.video_explainer.cli import app

ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg")
def test_cli_artifacts_grounding_and_resume(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("input").mkdir()
    Path("config").mkdir()
    config = (
        (ROOT / "config/video-explainer.toml").read_text(encoding="utf-8").replace("batch_size = 4", "batch_size = 2")
    )
    Path("config/video-explainer.toml").write_text(config, encoding="utf-8")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=64x48:r=5:d=2.4",
            "-c:v",
            "mpeg4",
            "input/video.mp4",
        ],
        check=True,
    )
    srt = Path("input/subtitle.srt")
    srt.write_text("1\n00:00:00,800 --> 00:00:01,300\n你好。\n", encoding="utf-8-sig")
    output = Path("output/video-explainer/video")
    calls = Counter()
    batches = []

    def respond(request):
        body = json.loads(request.content)
        user = body["messages"][1]["content"]
        if isinstance(user, list):
            payload = json.loads(user[0]["text"])
            frames = payload["frames"]
            assert len(frames) == len(user[1:])
            assert all(
                base64.b64decode(item["image_url"]["url"].split(",")[1]).startswith(b"\xff\xd8") for item in user[1:]
            )
            assert body["model"] == "qwen3-vl:8b"
            ids = [f["id"] for f in frames]
            batches.append(ids)
            calls["vision"] += 1
            if ids == ["F0003"] and calls["vision"] == 2:
                return httpx.Response(503, text="injected interruption")
            if ids == ["F0003"]:
                assert payload["profiles"][0]["id"] == "C001"
                assert payload["previous_scene"] == "窗边"
            result = {
                "observations": [
                    {
                        "id": fid,
                        "scene": "窗边",
                        "scene_change": fid == "F0002",
                        "people": [
                            {
                                "character_id": "C001" if payload["profiles"] else "NEW1",
                                "appearance": "蓝衣服",
                                "bbox": [100, 0, 400, 1000],
                                "action": "站立",
                                "expression": "微笑",
                            }
                        ],
                    }
                    for fid in ids
                ]
            }
        else:
            assert body["model"] == "qwen2.5:7b"
            payload = json.loads(user)
            if "frames" in payload:
                calls["events"] += 1
                result = {
                    "events": [
                        {"summary": "画面中有人站在窗边。", "frame_ids": ["F0001", "F0002"], "dialogue_ids": ["D0001"]}
                    ]
                }
            else:
                calls["narration"] += 1
                result = {
                    "sentences": [
                        {
                            "text": "窗边有人微笑。",
                            "event_ids": [payload["events"][0]["id"]],
                            "frame_ids": ["F0002"],
                            "dialogue_ids": ["D0001"],
                        }
                    ]
                }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result, ensure_ascii=False)}}]})

    new_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: new_client(transport=httpx.MockTransport(respond), **kw))
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, f"{result.output}\n{result.exception!r}"

    invoke("--through", "frames")
    assert not calls
    index = read(output / "01_frames/frames.json")
    assert [f["time_ms"] for f in index["frames"]] == [0, 1000, 2000]
    assert index["frames"][-1]["end_ms"] == 2400

    failed = runner.invoke(app, [])
    assert failed.exit_code == 1 and "503" in failed.output
    assert read(output / "run.json")["status"] == "failed"
    assert len(read(output / "02_visual_analysis/observations.json")["observations"]) == 2
    assert not (output / "06_narration/narration.json").exists()

    invoke()
    assert batches == [["F0001", "F0002"], ["F0003"], ["F0003"]]
    assert read(output / "03_characters/characters.json")["characters"][0]["sighting_count"] == 3
    cue = read(output / "04_dialogues/dialogues.json")["dialogues"][0]
    assert cue["shot_ids"] == ["S0001", "S0002"] and cue["speaker"] == "unknown"
    line = read(output / "06_narration/narration.json")["lines"][0]
    assert (line["start_ms"], line["end_ms"]) == (800, 2000)
    assert line["frame_ids"] == ["F0002"] and line["dialogue_ids"] == [cue["id"]]
    assert line["text"] in (output / "06_narration/narration.txt").read_text(encoding="utf-8")
    assert read(output / "run.json")["status"] == "complete"

    invoke()
    assert calls == {"vision": 3, "events": 1, "narration": 1}
    srt.write_text(srt.read_text(encoding="utf-8-sig").replace("你好", "再见"), encoding="utf-8")
    invoke("--through", "events")
    assert read(output / "04_dialogues/dialogues.json")["dialogues"][0]["text"] == "再见。"
    assert calls == {"vision": 3, "events": 2, "narration": 1}
    invoke("--from-stage", "narration")
    assert calls == {"vision": 3, "events": 2, "narration": 2}
